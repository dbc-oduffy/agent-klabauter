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
