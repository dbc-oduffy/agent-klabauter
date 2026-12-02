"""Addressing helpers: a unique case-folded owner resolves, several owners resolve to none, the typed stem filters live names."""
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


def test_nearest_stays_ranked_and_case_insensitive_for_vendored_callers():
    names = ["agent-klabauter-e7.mac-mini", "group-em-9d", "unrelated"]
    assert addressing.nearest("PROJECT-AGENT-KLABAUTER-E7", names)[0] == "agent-klabauter-e7.mac-mini"
    assert addressing.nearest("qqqq", ["abc"]) == ["abc"]
    assert addressing.nearest("", ["a"]) == []


def test_sharing_stem_lists_only_names_with_the_typed_stem():
    names = ["agent-klabauter-e7.mac-mini", "agent-klabauter-15", "example-retrieval-repo-68", "mistral-loc", "codex"]
    assert addressing.sharing_stem("agent-klabauter-em", names) == ["agent-klabauter-15", "agent-klabauter-e7.mac-mini"]


def test_sharing_stem_is_case_insensitive_and_dedupes():
    assert addressing.sharing_stem("PROJECT-AGENT-KLABAUTER-EM", ["agent-klabauter-e7", "agent-klabauter-e7"]) == ["agent-klabauter-e7"]


def test_sharing_stem_names_nothing_unrelated_and_has_no_similarity_fallback():
    assert addressing.sharing_stem("qqqq", ["abc", "qqqq-1"]) == ["qqqq-1"]
    assert addressing.sharing_stem("zzz-1", ["abc", "zzy-1"]) == []


def test_sharing_stem_uses_the_part_before_the_first_dot():
    assert addressing.sharing_stem("e7.box", ["e7.mac-mini", "zz.box-long"]) == ["e7.mac-mini"]


def test_sharing_stem_empty_or_non_str_name_and_empty_roster_give_nothing():
    assert addressing.sharing_stem("", ["a"]) == []
    assert addressing.sharing_stem(None, ["a"]) == []
    assert addressing.sharing_stem("a", []) == []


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


MUSE_A = "01a2319b-0000-7000-8000-000000000001"
MUSE_B = "01a2319b-ffff-7000-8000-000000000002"


def _router_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("addr_router", BIN / "unimatrix-peer-router.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _muse_row(directory, filename, target, endpoint, vendor="muse", name=None):
    import json
    import os
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(json.dumps({
        "pid": os.getpid(), "name": name or f"repo-{filename}", "messagingSocketPath": endpoint,
        "vendor": vendor, "target": target}), encoding="utf-8")


def test_muse_projects_its_session_id_prefix_and_other_vendors_do_not():
    from _unimatrix import protocol
    row = {"name": "n", "vendor": "muse", "target": MUSE_A}
    assert protocol.projected_addresses(row) == [MUSE_A, "muse-01a2319b"]
    assert protocol.projected_addresses({**row, "aliases": ["muse-" + MUSE_A]}) == [
        MUSE_A, "muse-" + MUSE_A, "muse-01a2319b"]
    assert "muse-01a2319b" not in protocol.projected_addresses({**row, "vendor": "mistral"})
    assert protocol.projected_addresses({**row, "target": "01a2319b"}) == []


def test_resolve_sender_resolves_one_live_muse_prefix_and_refuses_two_sharing_it(tmp_path):
    r = _router_module().Router([], sessions_dir=tmp_path / "s", state_dir=tmp_path / "state")
    _muse_row(tmp_path / "s", "a.json", MUSE_A, "ep-a")
    assert r.resolve_sender("muse-01a2319b") == "ep-a"
    _muse_row(tmp_path / "s", "b.json", MUSE_B, "ep-b")
    assert r.resolve_sender("muse-01a2319b", "fallback") == ""
    assert r.resolve_sender(MUSE_A) == "ep-a"


def test_two_muses_sharing_a_prefix_fold_to_none_for_the_prefix_and_one_for_the_full_id():
    cands = [(a, ("peer", "muse", n), a) for n, rows in (("m1", [MUSE_A, "muse-01a2319b"]), ("m2", [MUSE_B, "muse-01a2319b"]))
             for a in rows]
    assert addressing.fold_unique("muse-01a2319b", cands, own_box="mac-mini")[0] is None
    assert addressing.fold_unique(MUSE_A, cands, own_box="mac-mini")[0] is not None
