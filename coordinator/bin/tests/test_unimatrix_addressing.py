"""Addressing helpers: a unique case-folded owner resolves, several owners resolve to none, nearest is ranked."""
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import addressing  # noqa: E402

pytestmark = pytest.mark.complete


def test_unique_owner_resolves_to_canonical_name():
    cands = [("a1", "o1", "Group-EM-9d"), ("a2", "o2", "other")]
    assert addressing.fold_unique("group-em-9D", cands) == ("Group-EM-9d", ["Group-EM-9d"])


def test_one_owner_with_two_addresses_still_resolves():
    cands = [("a1", "o1", "Gem"), ("a2", "o1", "Gem")]
    assert addressing.fold_unique("GEM", cands) == ("Gem", ["Gem"])


def test_several_owners_return_every_name_and_resolve_to_none():
    cands = [("a1", "o1", "Gem"), ("a2", "o2", "gem"), ("a3", "o3", "GEM")]
    canonical, matches = addressing.fold_unique("gEm", cands)
    assert canonical is None
    assert matches == ["GEM", "Gem", "gem"]


def test_no_match_and_bad_name():
    cands = [("a1", "o1", "gem")]
    assert addressing.fold_unique("zzz", cands) == (None, [])
    assert addressing.fold_unique("", cands) == (None, [])
    assert addressing.fold_unique(None, cands) == (None, [])


def test_exact_case_name_preferred_when_one_owner_has_two_spellings():
    cands = [("a1", "o1", "Gem"), ("a2", "o1", "gem")]
    assert addressing.fold_unique("gem", cands)[0] == "gem"


def test_nearest_is_case_insensitive_and_ranked():
    names = ["agent-klabauter-e7.mac-mini", "group-em-9d", "unrelated"]
    assert addressing.nearest("PROJECT-AGENT-KLABAUTER-E7", names)[0] == "agent-klabauter-e7.mac-mini"


def test_nearest_stem_before_first_dot_scores():
    assert addressing.nearest("e7.box", ["e7.mac-mini", "zz.box-long"])[0] == "e7.mac-mini"


def test_nearest_limit_default_five_and_deterministic():
    names = [f"peer-{i}" for i in range(12)]
    first = addressing.nearest("peer", names)
    assert len(first) == 5
    assert first == addressing.nearest("peer", list(reversed(names)))
    assert first == sorted(first, key=lambda n: (-addressing._ratio("peer", n), n))


def test_nearest_no_cutoff_names_live_names():
    assert addressing.nearest("qqqq", ["abc"]) == ["abc"]


def test_nearest_empty_and_non_str():
    assert addressing.nearest("", ["a"]) == []
    assert addressing.nearest(None, ["a"]) == []
    assert addressing.nearest("a", []) == []


def test_nearest_dedupes_names():
    assert addressing.nearest("a", ["a", "a"]) == ["a"]


CLAUDE_OWNER = ("peer", "claude", "e7")


def test_own_box_suffix_folds_to_the_live_local_session_for_any_owner():
    cands = [("agent-klabauter-e7", CLAUDE_OWNER, "agent-klabauter-e7")]
    assert addressing.fold_unique("agent-klabauter-e7.Mac-mini", cands, own_box="mac-mini") == (
        "agent-klabauter-e7", ["agent-klabauter-e7"])


def test_own_box_suffix_folds_a_dotted_box_and_vibe_owner():
    cands = [("v1", ("peer", "vibe", "t"), "v1")]
    assert addressing.fold_unique("V1.mac-mini.local", cands, own_box="mac-mini.local")[0] == "v1"


def test_foreign_box_suffix_still_refuses_a_non_muse_owner():
    cands = [("agent-klabauter-e7", CLAUDE_OWNER, "agent-klabauter-e7")]
    assert addressing.fold_unique("agent-klabauter-e7.Machine-b", cands, own_box="mac-mini") == (None, [])
    assert addressing.fold_unique("agent-klabauter-e7.Mac-mini", cands) == (None, [])


def test_own_box_suffix_over_two_owners_resolves_to_none():
    cands = [("em", CLAUDE_OWNER, "em"), ("em", ("peer", "vibe", "t"), "em")]
    canonical, matches = addressing.fold_unique("em.mac-mini", cands, own_box="mac-mini")
    assert canonical is None and matches == ["em"]


MUSE_OWNER = ("peer", "muse", "m1")


def test_foreign_box_suffix_folds_a_muse_owned_stem():
    cands = [("muse-a", MUSE_OWNER, "muse-a")]
    assert addressing.fold_unique("Muse-A.Machine-b", cands, own_box="mac-mini") == ("muse-a", ["muse-a"])


def test_foreign_box_suffix_over_two_muse_owners_resolves_to_none():
    cands = [("muse-a", MUSE_OWNER, "muse-a"), ("muse-a", ("peer", "muse", "m2"), "muse-a")]
    assert addressing.fold_unique("muse-a.Machine-b", cands, own_box="mac-mini") == (None, ["muse-a"])
