"""near_misses / did_you_mean: a truncated-slug or prefix/containment name yields one suggestion; zero or several yield none."""
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import addressing  # noqa: E402

pytestmark = pytest.mark.complete

REGISTERED = "claude-unreal-holode-codex-machine-a-193"
TYPED = "example-game-workbench-repo-codex-machine-a-193"


def test_truncated_repo_slug_is_a_unique_near_miss():
    names = [REGISTERED, "agent-klabauter-a1"]
    assert addressing.near_misses(TYPED, names) == [REGISTERED]
    assert addressing.did_you_mean(TYPED, names) == f"; did you mean {REGISTERED}"


def test_prefix_and_containment_are_near_misses():
    assert addressing.near_misses("agent-klabauter", ["agent-klabauter-a1"]) == ["agent-klabauter-a1"]
    assert addressing.near_misses("x-agent-klabauter-a1-y", ["agent-klabauter-a1"]) == ["agent-klabauter-a1"]


def test_several_candidates_give_no_single_suggestion():
    names = [REGISTERED, "claude-unreal-holod-codex-machine-a-193"]
    assert len(addressing.near_misses(TYPED, names)) == 2
    assert addressing.did_you_mean(TYPED, names) == ""


def test_unrelated_exact_and_short_names_are_not_near_misses():
    assert addressing.near_misses(TYPED, ["agent-klabauter-a1", TYPED]) == []
    assert addressing.near_misses("a1", ["agent-klabauter-a1"]) == []
    assert addressing.near_misses("", [REGISTERED]) == []
    assert addressing.near_misses(None, [REGISTERED, None]) == []
    assert addressing.did_you_mean("zz-1", ["foo-em"]) == ""
