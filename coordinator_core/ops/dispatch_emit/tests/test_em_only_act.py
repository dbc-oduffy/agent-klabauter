"""em_only_act: a row whose only act is an agent-forbidden command is em-performed."""

from __future__ import annotations

from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import launches_heavy
from coordinator_core.ops.dispatch_emit.em_only_act import (
    code_deliverable,
    forbidden_sole_act,
    row_is_em_performed,
)

CMD = "pwsh -NoProfile -File scripts/build-plugin.ps1 -EngineVersion 5.8 -Plugins X"


def _row(body, **kw):
    raw = {"id": "B1", "title": "Build plugin", "change_kind": "verification",
           "agent_type": "coordinator:executor", "body": body}
    raw.update(kw)
    return raw


def test_example_game_repo_b1_row():
    raw = _row("Run the build:\n\n`%s`\n" % CMD, writes=[])
    assert forbidden_sole_act(raw) == CMD
    assert row_is_em_performed(raw) is True


def test_windows_backslash_form():
    raw = _row("`pwsh -File scripts\\build-plugin.ps1 -EngineVersion 5.8`", writes=[])
    assert forbidden_sole_act(raw) is not None


def test_fenced_posix_runuat():
    raw = _row("```\nRunUAT.sh BuildPlugin -Plugin=X\n```\n", writes=[])
    assert forbidden_sole_act(raw) == "RunUAT.sh BuildPlugin -Plugin=X"


def test_unrealbuildtool_exe_form():
    raw = _row('`& "Engine\\Build\\UnrealBuildTool.exe" Target Win64`', writes=[])
    assert forbidden_sole_act(raw) is not None


def test_write_act_keeps_agent():
    assert forbidden_sole_act(_row("`%s`" % CMD, writes=["a.cpp"])) is None
    assert row_is_em_performed(_row("`%s`" % CMD, writes=["a.cpp"])) is False


def test_writes_absent_is_unknown():
    assert forbidden_sole_act(_row("`%s`" % CMD)) is None


def test_writes_under_and_appends_keep_agent():
    assert forbidden_sole_act(_row("`%s`" % CMD, writes=[], writes_under=["src/"])) is None
    assert forbidden_sole_act(_row("`%s`" % CMD, writes=[], appends=["log.md"])) is None


def test_prose_mention_is_not_a_run():
    assert forbidden_sole_act(_row("Run scripts/build-plugin.ps1 later.", writes=[])) is None


def test_grep_mention_in_span_is_not_a_run():
    assert forbidden_sole_act(_row("`rg build-plugin.ps1 docs`", writes=[])) is None


def test_writes_empty_verification_row_is_em_performed():
    raw = _row("Run `pytest x`", writes=[])
    assert forbidden_sole_act(raw) is None
    assert row_is_em_performed(raw) is True


def test_verification_row_with_any_write_act_stays_agent():
    assert row_is_em_performed(_row("Run `pytest x`", writes=["a.md"])) is False
    assert row_is_em_performed(_row("Run `pytest x`", writes=[], writes_under=["src/"])) is False
    assert row_is_em_performed(_row("Run `pytest x`", writes=[], appends=["log.md"])) is False


def test_verification_row_without_writes_key_or_code_span_or_kind_stays_agent():
    assert row_is_em_performed(_row("Run `pytest x`")) is False
    assert row_is_em_performed(_row("Read the docs and report.", writes=[])) is False
    assert row_is_em_performed(_row("Run `pytest x`", writes=[], change_kind="script-edit")) is False


def test_declared_performer_em():
    assert row_is_em_performed({"performer": "em", "body": "nothing"}) is True
    assert row_is_em_performed({"performer": "em"}) is True


def test_non_str_body():
    assert forbidden_sole_act({"writes": [], "body": None}) is None


def test_launches_heavy_prefilter_path():
    assert launches_heavy("git log -- build-plugin.ps1") is False
    assert launches_heavy("cat x") is False
    assert launches_heavy(CMD) is True


def test_powershell_backtick_continuation_in_fence():
    body = "```powershell\npwsh -File scripts/build-plugin.ps1 `\n  -EngineVersion 5.8\n```\n"
    span = forbidden_sole_act(_row(body, writes=[]))
    assert span is not None and "build-plugin.ps1" in span


def test_blocked_on_em_only_capability_is_em_performed():
    for cap in ("Workflow tool", "the workflow tool (EM session only)", "Agent tool", "SendMessage"):
        raw = _row("Do it.", writes=["a.py"], blocked_on={"capability": cap, "probe": "x"})
        assert row_is_em_performed(raw) is True, cap


def test_blocked_on_an_ordinary_capability_stays_agent():
    raw = _row("Do it.", writes=["a.py"], blocked_on={"capability": "docker daemon", "probe": "docker ps"})
    assert row_is_em_performed(raw) is False
    assert row_is_em_performed(_row("Do it.", writes=["a.py"], blocked_on="Workflow")) is False


def test_em_run_true_is_em_performed():
    assert row_is_em_performed(_row("Do it.", writes=["a.md"], em_run=True)) is True
    assert row_is_em_performed(_row("Do it.", writes=["a.md"], em_run=False)) is False
    assert row_is_em_performed(_row("Do it.", writes=["a.md"], em_run="true")) is False


def test_code_deliverable_suffixes():
    for path in ("a.py", "b.TS", "c.js", "d.cs", "e.cpp", "f.h", "g.ps1"):
        assert code_deliverable({"writes": [path]}) is True, path
    assert code_deliverable({"writes": ["a.md", "b.yaml"]}) is False
    assert code_deliverable({"writes": []}) is False
    assert code_deliverable({}) is False
    assert code_deliverable({"writes_under": ["src/x.py"]}) is True
    assert code_deliverable({"writes_under": ["docs/"]}) is False
    assert code_deliverable({"writes": None, "writes_under": "a.py"}) is True


def test_declared_em_row_writing_code_routes_to_executor():
    assert row_is_em_performed({"performer": "em", "writes": ["x.py"]}) is False
    assert row_is_em_performed({"performer": "em", "writes": []}) is True
    assert row_is_em_performed({"em_run": True, "writes": ["x.py"]}) is False
    assert row_is_em_performed({"agent_type": "coordinator:em", "writes": ["x.ps1"]}) is False
    assert row_is_em_performed({"agent_type": "coordinator:em", "writes_under": ["a/b.cs"]}) is False
    assert row_is_em_performed({"agent_type": "coordinator:em", "writes": ["x.md"]}) is True


def test_em_only_capability_and_forbidden_act_stay_em_for_a_code_row():
    blocked = _row("Do it.", writes=["a.py"], blocked_on={"capability": "Workflow tool", "probe": "x"})
    assert row_is_em_performed({**blocked, "performer": "em"}) is True
    assert row_is_em_performed(_row("Do it.", writes=["a.py"], performer="em")) is False


def test_ruling_ask_row_is_em_performed():
    body = "Ask coordinator:apm: may the engine row admit the closure?\n\nQuote the entry.\n"
    assert row_is_em_performed(_row(body, writes=[])) is True
    assert row_is_em_performed(_row("\n  ask `coordinator:apm`: may we?", writes=[])) is True
    assert row_is_em_performed(_row(body)) is True


def test_write_row_mentioning_the_apm_stays_agent():
    assert row_is_em_performed(_row("Edit a.py. Ask coordinator:apm later.", writes=["a.py"])) is False
    assert row_is_em_performed(_row("Ask coordinator:apm: may we?", writes=["a.py"])) is False
    assert row_is_em_performed(_row("Ask coordinator:apm: may we?", writes=[], appends=["x.md"])) is False
    assert row_is_em_performed(_row("Update the doc; coordinator:apm ruled it.", writes=[])) is False


def test_em_run_row_naming_a_non_claude_family_is_not_em_performed():
    for family in ("codex", "grok", "agy"):
        raw = {"em_run": True, "writes": ["a.md"], "family": family}
        assert row_is_em_performed(raw) is False, family
    assert row_is_em_performed({"performer": "em", "writes": ["a.md"], "family": "codex"}) is False
    assert row_is_em_performed({"agent_type": "coordinator:em", "writes": ["a.md"], "family": "grok"}) is False


def test_em_run_row_with_no_or_claude_family_stays_em_performed():
    assert row_is_em_performed({"em_run": True, "writes": ["a.md"]}) is True
    assert row_is_em_performed({"em_run": True, "writes": ["a.md"], "family": "claude"}) is True
    assert row_is_em_performed({"em_run": True, "writes": ["a.md"], "family": ""}) is True


def test_invalid_family_is_not_em_performed_so_spine_read_refuses_it():
    assert row_is_em_performed({"em_run": True, "writes": ["a.md"], "family": "gpt"}) is False


def test_a_family_does_not_lift_a_genuine_em_only_act():
    blocked = _row("Do it.", writes=["a.md"], family="codex", blocked_on={"capability": "Workflow tool", "probe": "x"})
    assert row_is_em_performed(blocked) is True
    assert row_is_em_performed(_row(f"Run `{CMD}`.", writes=[], family="codex")) is True
    assert row_is_em_performed(_row("Ask coordinator:apm: may we?", writes=[], family="codex")) is True
