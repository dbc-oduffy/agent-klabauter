"""`--plan <path>` on workstream-complete-assemble brief/apply feeds
`decisions.governing_plan_path`; the no-governing-plan point names the flag."""
from __future__ import annotations

import json

from coordinator_core import workstream_complete as wsc
from coordinator_core.workstream_complete import apply as wsc_apply
from coordinator_core.workstream_complete.judgments import build_no_governing_plan_judgment_point
import pytest


def test_take_plan_flag_both_spellings_and_missing_value() -> None:
    assert wsc.take_plan_flag(["--plan", "p.md", "--decisions", "{}"]) == (["--decisions", "{}"], "p.md", None)
    assert wsc.take_plan_flag(["--plan=p.md"]) == ([], "p.md", None)
    assert wsc.take_plan_flag(["--plan"])[2] is not None


def test_merge_plan_flag_never_overrides_decisions() -> None:
    assert wsc.merge_plan_flag(None, "p.md") == {"governing_plan_path": "p.md"}
    assert wsc.merge_plan_flag({"governing_plan_path": "x.md"}, "p.md") == {"governing_plan_path": "x.md"}
    assert wsc.merge_plan_flag({"a": 1}, None) == {"a": 1}


def test_brief_cli_passes_plan_into_decisions(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen = {}
    monkeypatch.setattr(wsc, "brief", lambda decisions, *a, **k: seen.update(decisions) or {})
    assert wsc.main(["brief", "--plan", "docs/plans/p.md"]) == wsc.EXIT_OK
    assert seen == {"governing_plan_path": "docs/plans/p.md"}
    capsys.readouterr()


def test_brief_cli_rejects_plan_without_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert wsc.main(["brief", "--plan"]) == wsc.EXIT_USAGE


def test_apply_cli_passes_plan_into_decisions(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen = {}

    def fake_apply(decisions=None):
        seen.update(decisions or {})
        return 0, {}

    monkeypatch.setattr(wsc_apply, "apply", fake_apply)
    assert wsc_apply.main(["--plan", "docs/plans/p.md"]) == 0
    assert seen == {"governing_plan_path": "docs/plans/p.md"}
    json.loads(capsys.readouterr().out)


def test_take_commits_flag_both_spellings_repeats_and_missing_value() -> None:
    assert wsc.take_commits_flag(["--commits", "abc1234,def5678", "--x"]) == (["--x"], ["abc1234", "def5678"], None)
    assert wsc.take_commits_flag(["--commits=abc1234", "--commits", "def5678"]) == ([], ["abc1234", "def5678"], None)
    assert wsc.take_commits_flag(["--x"]) == (["--x"], None, None)
    assert wsc.take_commits_flag(["--commits"])[2] is not None
    assert wsc.take_commits_flag(["--commits="])[2] is not None


def test_merge_commits_flag_never_overrides_decisions() -> None:
    assert wsc.merge_commits_flag(None, ["abc1234"]) == {"workstream_commits": ["abc1234"]}
    assert wsc.merge_commits_flag({"workstream_commits": ["x"]}, ["abc1234"]) == {"workstream_commits": ["x"]}
    assert wsc.merge_commits_flag({"a": 1}, None) == {"a": 1}


def test_workstream_commits_is_a_declared_key() -> None:
    assert "workstream_commits" in wsc.FREE_VALUE_KEYS


def test_brief_cli_passes_commits_into_decisions(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen = {}
    monkeypatch.setattr(wsc, "brief", lambda decisions, *a, **k: seen.update(decisions) or {})
    assert wsc.main(["brief", "--commits", "abc1234,def5678"]) == wsc.EXIT_OK
    assert seen == {"workstream_commits": ["abc1234", "def5678"]}
    capsys.readouterr()


def test_brief_cli_rejects_commits_without_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert wsc.main(["brief", "--commits"]) == wsc.EXIT_USAGE


def test_apply_cli_accepts_commits_flag(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen = {}

    def fake_apply(decisions=None):
        seen.update(decisions or {})
        return 0, {}

    monkeypatch.setattr(wsc_apply, "apply", fake_apply)
    assert wsc_apply.main(["--commits", "abc1234"]) == 0
    assert seen == {"workstream_commits": ["abc1234"]}
    capsys.readouterr()


def test_no_governing_plan_evidence_names_the_flag() -> None:
    assert "--plan" in build_no_governing_plan_judgment_point()["evidence"]
