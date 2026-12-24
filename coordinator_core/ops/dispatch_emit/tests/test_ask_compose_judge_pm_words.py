"""The objective gate's judge reads the recorded PM words and treats an instrument scope miss as a failing axis."""

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.review_mint.execute_review import PM_WORDS_RULE, PM_WORDS_SEARCH

_OBJ = {"attempts_n": 2, "minutes": 90, "tokens": 1_000_000, "ceiling_spend_usd": 10.0,
        "ceiling_wall_minutes": 480, "falsifier_script": "state/warp/run-1/falsify.py"}


def _block() -> str:
    return ask_compose._objective_js(
        head="HEAD", anchor="ANCHOR", session_tail="", run_id="run-1",
        objective_rel="state/warp/run-1/objective.json", settings={**ask_compose.objective_defaults(), **_OBJ},
        credited_js="[]",
    )


def _judge_prompt(block: str) -> str:
    at = block.index("Objective gate. The falsifier ruled not_met.")
    return block[at: block.index("Do not edit the falsifier", at)]


def test_the_objective_judge_prompt_carries_the_pm_words_rule():
    prompt = _judge_prompt(_block())
    for needle in (
        "pm-intent.md",
        "relayed-ask.md",
        "requirements.md",
        "Search the whole tree",
        "SCOPE_SMALLER_THAN_REQUIREMENT",
    ):
        assert needle in prompt, needle
    assert "baton.pm_turns" not in prompt
    assert "delta plan widens the instrument" in prompt
    assert "Return `coverage`" not in prompt


def test_the_terminal_judge_rule_extends_the_search_the_objective_judge_reads():
    assert PM_WORDS_RULE.startswith(PM_WORDS_SEARCH)
    assert "SCOPE_SMALLER_THAN_REQUIREMENT" in PM_WORDS_RULE
    assert "requirements.md" in PM_WORDS_RULE and "baton.pm_turns" not in PM_WORDS_RULE


def _repo(tmp_path, roots):
    (tmp_path / "tools" / "a").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tools" / "b").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tools" / "a" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tools" / "b" / "y.py").write_text("y = 1\n", encoding="utf-8")
    (tmp_path / "falsify.py").write_text(f"ROOTS = {roots!r}\n", encoding="utf-8")
    return tmp_path


_PLAN = (
    "---\nprime_exit_criterion:\n  falsifier:\n    how: python falsify.py\n    requirement_scope:\n"
    "      sites_command: git ls-files tools\n      roots: [tools]\n---\n# plan\n"
)


def test_judge_coverage_report_names_the_site_a_narrow_instrument_misses_and_passes_a_wide_one(
    tmp_path, monkeypatch
):
    from coordinator_core.ops.dispatch_emit.emit import _judge_coverage_report
    from coordinator_core.verify_coverage import coverage

    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: ("tools/a/x.py\ntools/b/y.py\n", ""))
    narrow = _judge_coverage_report(_PLAN, {"how": "python falsify.py"}, _repo(tmp_path, ["tools/a"]))
    assert narrow["verdict"] == "SCOPE_SMALLER_THAN_REQUIREMENT"
    assert narrow["missed_sites"] == ["tools/b/y.py"]
    wide = _judge_coverage_report(_PLAN, {"how": "python falsify.py"}, _repo(tmp_path, ["tools"]))
    assert wide["verdict"] == "COVERED"


def test_judge_coverage_report_is_absent_without_a_falsifier_or_plan_text(tmp_path):
    from coordinator_core.ops.dispatch_emit.emit import _judge_coverage_report

    assert _judge_coverage_report(_PLAN, None, tmp_path) is None
    assert _judge_coverage_report("", {"how": "python falsify.py"}, tmp_path) is None
    assert _judge_coverage_report("---\nx: 1\n---\n", {"how": "python falsify.py"}, tmp_path) is None


def test_both_compose_criterion_judge_calls_share_the_kwargs_that_carry_coverage_report():
    import inspect

    from coordinator_core.ops.dispatch_emit import emit

    src = inspect.getsource(emit._compose_script_body)
    assert src.count("compose_criterion_judge(") == 2
    assert src.count("**judge_brief_kwargs") == 2
    assert "coverage_report=_judge_coverage_report(" in src
