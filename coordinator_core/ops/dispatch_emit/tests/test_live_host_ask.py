"""A live-host question is never emitted on web, repo or unreal targets alone; a valid local probe keeps it."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import live_host_ask as lh
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
LIVE = [
    "Read-only inventory of builds and process ids on the Gipsy box",
    "Which Unreal versions are installed on the Tangerine workstation?",
    "List the processes running on this machine",
    "What is currently running on the build server?",
    "Which Python is installed on alice's workstation?",
]
NOT_LIVE = [
    "How does Unreal's build process work on Windows?",
    "Which Unreal versions support Nanite foliage?",
    "How are process ids assigned on Linux?",
    "Which package managers are currently used on a Windows machine?",
    "Which local models run best on a desktop with 24 GB of VRAM, running at 30 tokens a second?",
    "How does Tokio schedule tasks running on the server?",
    "What free disk does Unreal 5.8 need on a build server?",
    "Research how Niagara GPU emitters interact with Lumen reflections in UE5.",
    "Research fine-grained hair sub-type labelling from single photos, feeding hsvc-02 (example-game-workbench-repo).",
    "",
]
ALLOW = {"claude-json-keys": False, "p4-readonly": ("changes",)}


@pytest.fixture(params=["ue", "plain"])
def repo(request, monkeypatch: pytest.MonkeyPatch) -> str:
    route = dict(ROUTE) if request.param == "ue" else None
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: route)
    return request.param


@pytest.mark.parametrize("text", LIVE)
def test_predicate_true_for_live_host_text(text: str) -> None:
    assert lh.is_live_host_text(text)


@pytest.mark.parametrize("text", NOT_LIVE)
def test_predicate_false_for_a_topic(text: str) -> None:
    assert not lh.is_live_host_text(text)


def test_predicate_ignores_non_text() -> None:
    assert not lh.is_live_host_text(None) and not lh.is_live_host_text(3)


def test_live_question_is_never_defaulted_to_unreal_and_other_questions_go_out(repo, tmp_path: Path) -> None:
    skipped: list = []
    out = re_.normalize_scout_questions(tmp_path, [LIVE[0], "What is Lumen?"], ALLOW, skipped)
    assert [q["text"] for q in out] == ["What is Lumen?"]
    assert [(s["question"], s["target"]) for s in skipped] == [(1, lh.LIVE_HOST_TARGET)]
    assert "--amend-route" in skipped[0]["remedy"]
    assert "live host" in re_.not_researched_block(skipped, [LIVE[0], "What is Lumen?"])


@pytest.mark.parametrize("targets", [["web"], ["repo:."], [{"target": "web", "ref": ""}]])
def test_live_question_on_given_non_local_targets_is_skipped(repo, tmp_path: Path, targets) -> None:
    skipped: list = []
    out = re_.normalize_scout_questions(tmp_path, [{"text": LIVE[1], "targets": targets}, "plain question"], ALLOW, skipped)
    assert [q["text"] for q in out] == ["plain question"]
    assert skipped[0]["target"] == lh.LIVE_HOST_TARGET


def test_live_question_with_explicit_unreal_target_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))
    skipped: list = []
    out = re_.normalize_scout_questions(tmp_path, [{"text": LIVE[2], "target": "unreal"}, "q2"], ALLOW, skipped)
    assert [q["text"] for q in out] == ["q2"] and skipped[0]["target"] == lh.LIVE_HOST_TARGET


def test_valid_local_probe_keeps_the_question_on_that_probe_only(repo, tmp_path: Path) -> None:
    q = {"text": LIVE[0], "targets": ["web", "local:claude-json-keys"]}
    out = re_.normalize_scout_questions(tmp_path, [q], ALLOW, [])
    assert out[0]["targets"] == [{"target": "local", "ref": "claude-json-keys"}]


def test_invalid_local_probe_is_skipped_not_kept(repo, tmp_path: Path) -> None:
    skipped: list = []
    out = re_.normalize_scout_questions(tmp_path, [{"text": LIVE[0], "target": "local", "ref": "ps-list"}, "q2"], ALLOW, skipped)
    assert [q["text"] for q in out] == ["q2"] and skipped[0]["target"] == "local"


@pytest.mark.parametrize("question", [LIVE[0], {"text": LIVE[0], "target": "web"}])
def test_only_live_questions_refuse_with_the_remedy(repo, tmp_path: Path, question) -> None:
    with pytest.raises(PipelineEmitRefused) as err:
        re_.normalize_scout_questions(tmp_path, [question], ALLOW, [])
    text = " ".join(err.value.args[0] if err.value.args and isinstance(err.value.args[0], list) else map(str, err.value.args))
    assert "live state of a machine" in text and "sizing-assemble --amend-route" in text and "--route" in text


def test_non_live_ue_topic_keeps_the_unreal_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))
    out = re_.normalize_scout_questions(tmp_path, ["How does Nanite cull?"], ALLOW, [])
    assert out[0]["targets"][0]["target"] == "unreal"
