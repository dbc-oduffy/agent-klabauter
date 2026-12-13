"""Research emit in a UE repo whose route cannot resolve: an optional UE target is skipped, a sole or required one refuses."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import _research_contract as rc
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

_PROBE_ROOT = Path(__file__).parent / "fixtures" / "pipeline_research_probe"
_REASON = "UE repo research cannot route: plugin example-retrieval-repo-ue-addon declares no pre-planning provider; install it, never fall back to the web"
_ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _PROBE_ROOT)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-ue-skip")
    return tmp_path


@pytest.fixture
def unroutable(monkeypatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: _REASON)


def _emit(repo, questions, question_targets):
    block = {"value_class": "scouts", "appetite": "medium", "questions": questions, "question_targets": question_targets}
    (repo / "state" / "sizings" / "s.yaml").write_text(yaml.safe_dump({"research": block}), encoding="utf-8")
    return op_module._research_route_setup({}, repo, "state/sizings/s.yaml", None)[0]


_MIXED_QS = ["Web question?", "Local question?", "Unreal question?"]


def _mixed_targets(need="optional"):
    return [
        {"question": 1, "source": "web"},
        {"question": 2, "source": "local", "ref": "claude-json-keys"},
        {"question": 3, "source": "unreal", "need": need},
    ]


def test_mixed_sizing_emits_web_and_local_legs_and_reports_the_ue_leg_skipped(repo, unroutable):
    ctx = _emit(repo, _MIXED_QS, _mixed_targets())
    assert [t["targets"] for t in ctx["shape"]["scout_targets"]] == [
        [{"target": "web", "ref": ""}],
        [{"target": "local", "ref": "claude-json-keys"}],
    ]
    (skip,) = ctx["shape"]["skipped_targets"]
    assert skip["question"] == 3 and skip["target"] == rc.UE_SOURCE
    assert "declares no pre-planning provider" in skip["reason"]
    assert "--amend-research" in skip["remedy"]
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert "Unreal question? (not researched: UE leg skipped:" in ask
    assert "## Not researched" in ask


def test_need_less_ue_target_is_skipped_while_another_target_routes(repo, unroutable):
    targets = _mixed_targets()
    del targets[2]["need"]
    ctx = _emit(repo, _MIXED_QS, targets)
    assert [s["question"] for s in ctx["shape"]["skipped_targets"]] == [3]


def test_bare_question_in_an_unroutable_ue_repo_is_the_skippable_ue_target(repo, unroutable):
    ctx = _emit(repo, ["Web question?", "How does the Unreal Engine actor component lifecycle work?"], [{"question": 1, "source": "web"}])
    assert [s["question"] for s in ctx["shape"]["skipped_targets"]] == [2]
    assert [t["targets"] for t in ctx["shape"]["scout_targets"]] == [[{"target": "web", "ref": ""}]]


def test_mixed_target_question_keeps_its_routable_target_and_records_the_ue_one(repo, unroutable):
    targets = [{"question": 1, "source": "web"}, {"question": 1, "source": "unreal", "need": "optional"}]
    ctx = _emit(repo, ["Both?"], targets)
    assert ctx["shape"]["scout_targets"][0]["targets"] == [{"target": "web", "ref": ""}]
    assert [s["question"] for s in ctx["shape"]["skipped_targets"]] == [1]


def test_ue_only_sizing_refuses_naming_the_amend_remedy(repo, unroutable):
    with pytest.raises(PipelineEmitRefused) as err:
        _emit(repo, ["Unreal question?"], [{"question": 1, "source": "unreal", "need": "optional"}])
    assert "--amend-research" in " ".join(err.value.reasons)
    assert "declares no pre-planning provider" in " ".join(err.value.reasons)


def test_required_ue_target_refuses_though_siblings_route(repo, unroutable):
    with pytest.raises(PipelineEmitRefused) as err:
        _emit(repo, _MIXED_QS, _mixed_targets("required"))
    text = " ".join(err.value.reasons)
    assert "scout question 3" in text and "--amend-research" in text


def test_unknown_need_is_refused(repo, unroutable):
    with pytest.raises(PipelineEmitRefused, match="need 'maybe'"):
        _emit(repo, _MIXED_QS, _mixed_targets("maybe"))


def test_ue_route_for_refusal_names_the_amend_remedy(unroutable, tmp_path):
    with pytest.raises(PipelineEmitRefused) as err:
        re_.ue_route_for(tmp_path)
    assert "--amend-research" in err.value.reasons[0] and "declares no pre-planning provider" in err.value.reasons[0]


def test_routable_ue_repo_is_unchanged_and_skips_nothing(repo, monkeypatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(_ROUTE))
    ctx = _emit(repo, ["Q?"], [{"question": 1, "source": "unreal", "need": "optional"}])
    assert "skipped_targets" not in ctx["shape"]
    assert ctx["shape"]["scout_targets"][0]["targets"] == [{"target": rc.UE_SOURCE, "ref": ""}]


def test_non_ue_repo_ignores_need_and_never_carries_it(repo, monkeypatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: None)
    ctx = _emit(repo, ["Q?"], [{"question": 1, "source": "web", "need": "optional"}])
    assert ctx["shape"]["scout_targets"][0]["targets"] == [{"target": "web", "ref": ""}]
    assert "skipped_targets" not in ctx["shape"]
