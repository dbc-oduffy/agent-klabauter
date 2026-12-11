"""A publish mirror registered as the content root must not capture the central receiver, nor be suggested back."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.fleet import _memo_resolver as mr

CENTRAL = {"content-root-em"}


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mirror = tmp_path / "coordinator-claude"
    working = tmp_path / "content-checkout"
    mirror.mkdir()
    working.mkdir()
    repos = {"repos.content_root": str(working)}
    monkeypatch.setattr(mr, "read_central_receiver_ids", lambda: set(CENTRAL))
    monkeypatch.setattr(mr, "read_receiver_aliases", lambda: {})
    monkeypatch.setattr(mr, "read_doe_identity", lambda: {"centralReceiverIds": ["content-root-em"]})
    monkeypatch.setattr(mr, "read_registry_repos", lambda: dict(repos))
    return repos, mirror, working


def test_mirror_registered_as_content_root_is_not_a_central_match(box) -> None:
    repos, mirror, _ = box
    assert list(mr._central_fan_in_matches(set(CENTRAL), repos)) == ["repos.content_root"]
    repos["repos.content_root"] = str(mirror)
    assert list(mr._central_fan_in_matches(set(CENTRAL), repos)) == []


def test_refusal_suggests_an_id_that_resolves_to_the_working_tree(box) -> None:
    _, mirror, _ = box
    text = mr.never_inbox_mirror_refusal("coordinator-claude-em", mirror)
    assert text is not None
    assert "Send coordinator/doctrine topics to content-root-em.\n" in text
    assert "engine/klabauter" not in text


def test_refusal_names_no_bouncing_id_when_only_the_mirror_is_registered(box, monkeypatch) -> None:
    repos, mirror, _ = box
    repos["repos.content_root"] = str(mirror)
    text = mr.never_inbox_mirror_refusal("content-root-em", mirror)
    assert text is not None
    assert "Send coordinator/doctrine topics" not in text
    assert "register repos.content_root" in text
