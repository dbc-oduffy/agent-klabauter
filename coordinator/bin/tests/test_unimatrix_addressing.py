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


@pytest.mark.parametrize(("typed", "names", "vendor"), [
    ("ALPHA", ["ALpha", "Alpha"], "claude"),
    ("ALPHA.work.local", ["ALpha", "Alpha"], "claude"),
    ("ALPHA-work", ["ALpha", "Alpha"], "claude"),
    ("ALPHA.desk-lan", ["ALpha.desk.local", "Alpha.Desk"], "claude"),
    ("ALPHA-desk", ["ALpha.desk.local", "Alpha.Desk"], "claude"),
    ("ALPHA.foreign", ["ALpha", "Alpha"], "muse"),
])
def test_bridge_faces_fold_by_session_identity(typed, names, vendor):
    peer, registered = names
    candidates = [(peer, ("peer", vendor, SID), peer), (registered, (vendor, SID), registered)]
    assert addressing.fold_unique(typed, candidates, own_box="work.local") == (registered, sorted(names))
    assert addressing.fold_unique(typed, candidates[::-1], own_box="work.local") == (registered, sorted(names))

    for other_owner in ((vendor, "other-session"), ("codex", SID), (vendor, SID.upper()), (vendor, "")):
        distinct = [candidates[0], (registered, other_owner, registered)]
        if vendor == "muse" and other_owner[0] != vendor:
            continue  # Foreign dot suffixes only match Muse candidates.
        assert addressing.fold_unique(typed, distinct, own_box="work.local") == (None, sorted(names))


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
    assert addressing.sharing_stem("e7.mac-mini", ["e7.Mac-mini", "zz.mac-mini-long"]) == ["e7.Mac-mini"]
    assert addressing.sharing_stem("e7.box", ["e7.mac-mini", "zz.box-long"]) == []


def test_sharing_stem_with_a_box_suffix_never_lists_a_name_on_another_box():
    names = ["proj-be", "proj-7.Mac-mini", "proj-9.Machine-b"]
    boxes = {"proj-be": "Machine-a", "proj-7.Mac-mini": "Mac-mini", "proj-9.Machine-b": "Machine-b"}
    assert addressing.sharing_stem("proj-23.mac-mini-lan", names, own_box="machine-a", boxes=boxes) == ["proj-7.Mac-mini"]
    assert addressing.sharing_stem("PROJ-23.MAC-MINI", names, own_box="machine-a") == ["proj-7.Mac-mini"]
    assert addressing.sharing_stem("proj-23.machine-a", names, own_box="machine-a") == ["proj-be"]
    assert addressing.sharing_stem("proj-23.nowhere-lan", names, own_box="machine-a", boxes=boxes) == []


def test_sharing_stem_without_a_typed_box_lists_every_box_and_keeps_unknown_boxes():
    names = ["proj-be", "proj-7.Mac-mini"]
    assert addressing.sharing_stem("proj-23", names, own_box="machine-a") == ["proj-7.Mac-mini", "proj-be"]
    assert addressing.sharing_stem("proj-23.mac-mini", names) == ["proj-7.Mac-mini", "proj-be"]


def test_every_box_spelling_folds_to_the_one_mirror_candidate():
    owner = ("peer", "claude", "t")
    cands = [("beta.Mac-mini", owner, "beta.Mac-mini")]
    for typed in ("beta.mac-mini", "BETA.MAC-MINI", "beta.mac-mini-lan", "beta.Mac-mini.local", "beta.Mac-mini-LAN"):
        assert addressing.fold_unique(typed, cands, own_box="machine-a") == ("beta.Mac-mini", ["beta.Mac-mini"]), typed
    assert addressing.fold_unique("beta.machine-b", cands, own_box="machine-a") == (None, [])
    assert addressing.fold_unique("other.mac-mini", cands, own_box="machine-a") == (None, [])


def test_spelling_fold_over_two_owners_resolves_to_none():
    cands = [("beta.Mac-mini", ("peer", "claude", "a"), "beta.Mac-mini"),
             ("beta.mac-mini-lan", ("peer", "claude", "b"), "beta.mac-mini-lan")]
    canonical, matches = addressing.fold_unique("beta.mac-mini.local", cands, own_box="machine-a")
    assert canonical is None and matches == ["beta.Mac-mini", "beta.mac-mini-lan"]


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


SID = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
TITLE = "Recovery project agent-klabauter handoff pickup"


def _protocol():
    from _unimatrix import protocol
    return protocol


def _claude_row(**over):
    return {"name": TITLE, "nameSource": "auto", "sessionId": SID, "cwd": "/Users/x/agent-klabauter", **over}


def test_minted_name_projects_folder_and_id_for_a_titled_claude_row():
    assert _protocol().minted_name(_claude_row()) == "agent-klabauter-2cb8"
    assert _protocol().minted_name(_claude_row(nameSource="user")) == "agent-klabauter-2cb8"


def test_minted_name_prefers_the_memoed_derived_name_for_a_retitled_row():
    assert _protocol().minted_name(_claude_row(), {SID: "agent-klabauter-1d"}) == "agent-klabauter-1d"


def test_minted_name_keeps_a_derived_or_unsourced_row_and_a_non_claude_row():
    p = _protocol()
    assert p.minted_name(_claude_row(name="agent-klabauter-1d", nameSource="derived"), {SID: "other-1"}) == "agent-klabauter-1d"
    assert p.minted_name({"name": "em-1", "sessionId": SID}) == "em-1"
    assert p.minted_name(_claude_row(vendor="codex")) == TITLE


def test_agent_row_names_the_minted_name_and_carries_the_title():
    p = _protocol()
    row = p.agent_row(_claude_row(), "mac-mini", {SID: "agent-klabauter-1d"})
    assert row["name"] == "agent-klabauter-1d-mac-mini" and row["title"] == TITLE
    assert "title" not in p.agent_row({"name": "em-1", "sessionId": "abc"}, "mac-mini")
    assert p.agent_row(_claude_row(vendor="codex"), "mac-mini")["name"] == TITLE


def test_a_task_titled_claude_row_lists_as_repo_id_box_never_the_title():
    p = _protocol()
    for source in ("user", "auto"):
        row = p.agent_row(_claude_row(nameSource=source), "machine-b")
        assert row["name"] == "agent-klabauter-2cb8-machine-b"
        assert TITLE not in row["name"] and row["title"] == TITLE


def test_agent_row_suffix_is_the_short_box_slug_for_every_claude_row():
    p = _protocol()
    assert p.agent_row(_claude_row(), "Machine-b.local")["name"] == "agent-klabauter-2cb8-machine-b"
    far = p.agent_row(_claude_row(**{p.BOX_FIELD: "other-box"}), "mac-mini")
    assert far["name"] == "agent-klabauter-2cb8-other-box" and far["this_box"] is False
    assert p.minted_name(_claude_row()) == "agent-klabauter-2cb8"
    assert p.agent_row(_claude_row(vendor="codex"), "mac-mini")["name"] == TITLE


def test_agent_row_leaves_a_box_qualified_minted_name_without_a_second_box_suffix():
    p = _protocol()
    row = p.agent_row(_claude_row(name="grok-agent-klabauter-1a2b3c4d-on-machine-b", nameSource="derived"), "mac-mini")
    assert row["name"] == "grok-agent-klabauter-1a2b3c4d-on-machine-b"
    assert p.agent_row(_claude_row(nameSource="derived", name="agent-klabauter-1d"), "mac-mini")["name"] == "agent-klabauter-1d-mac-mini"


@pytest.mark.parametrize("box", ["Machine-b.local", "mac-mini", "Box_With Spaces!", "x" * 40, "a.b.c", "---", "Δ"])
def test_box_slug_agrees_with_the_slug_the_external_registry_mints(box):
    from coordinator_core.session import external_registry as registry
    assert (addressing.box_slug(box) or "box") == registry._slug(box.split(".")[0], addressing.BOX_SLUG_CAP, "box")


def test_roster_lists_a_local_and_a_bridged_claude_row_as_repo_id_box_and_both_old_names_resolve():
    p = _protocol()
    local = p.agent_row({"name": "agent-klabauter-ca", "nameSource": "derived", "sessionId": "ca00"}, "Machine-b.local")
    bridged = p.agent_row({"name": "agent-klabauter-2cb8.Mac-mini", "nameSource": "derived", "sessionId": "2cb8",
                           p.BOX_FIELD: "Mac-mini"}, "Machine-b.local")
    assert local["name"] == "agent-klabauter-ca-machine-b"
    assert bridged["name"] == "agent-klabauter-2cb8-mac-mini" and bridged["this_box"] is False
    assert "." not in bridged["name"] and p.listed_name(bridged["name"], "Mac-mini") == bridged["name"]
    cands = [("a1", "o1", "agent-klabauter-ca"), ("a2", "o2", "agent-klabauter-2cb8.Mac-mini"), ("a3", "o3", "other-1")]
    for typed, want in (("agent-klabauter-ca-machine-b", "agent-klabauter-ca"), ("agent-klabauter-ca", "agent-klabauter-ca"),
                        ("agent-klabauter-2cb8-mac-mini", "agent-klabauter-2cb8.Mac-mini"),
                        ("agent-klabauter-2cb8.Mac-mini", "agent-klabauter-2cb8.Mac-mini")):
        assert addressing.fold_unique(typed, cands, own_box="Machine-b.local")[0] == want, typed
    assert addressing.fold_unique("agent-klabauter-2cb8-machine-a", cands, own_box="Machine-b.local")[0] is None


def test_a_bridged_listed_name_shared_by_two_owners_is_ambiguous():
    cands = [("a1", "o1", "x-1.Mac-mini"), ("a2", "o2", "X-1.mac-mini")]
    canonical, matches = addressing.fold_unique("x-1-mac-mini", cands, own_box="machine-b")
    assert canonical is None and len(matches) == 2


def test_listed_and_bare_claude_names_both_resolve_on_the_own_box():
    minted = "agent-klabauter-2cb8"
    cands = [("a1", "o1", minted), ("a2", "o2", "other-1")]
    listed = _protocol().agent_row(_claude_row(), "machine-b")["name"]
    assert addressing.fold_unique(listed, cands, own_box="machine-b") == (minted, [minted])
    assert addressing.fold_unique(minted, cands, own_box="machine-b") == (minted, [minted])
    assert addressing.fold_unique(listed.upper(), cands, own_box="machine-b")[0] == minted
    assert addressing.fold_unique(listed, cands, own_box="other-box")[0] is None
    assert addressing.fold_unique(listed, cands)[0] is None


def test_auto_title_address_stays_the_projection_only_for_unaddressable_auto_names():
    p = _protocol()
    assert p.auto_title_address(_claude_row()) == "agent-klabauter-2cb8"
    assert p.auto_title_address(_claude_row(name="job-1")) == ""
    assert p.auto_title_address(_claude_row(nameSource="user")) == ""


def test_memo_round_trip_records_only_derived_claude_rows_and_read_never_raises(tmp_path):
    p = _protocol()
    assert p.read_minted_memo(tmp_path / "missing") == {}
    (tmp_path / "minted-names.json").write_text("not json", encoding="utf-8")
    assert p.read_minted_memo(tmp_path) == {}
    memo = p.record_minted(tmp_path, [_claude_row(name="agent-klabauter-1d", nameSource="derived"), _claude_row(sessionId="zz"),
                                      {"name": "cx", "sessionId": "q", "vendor": "codex"}])
    assert memo == {SID: "agent-klabauter-1d"} == p.read_minted_memo(tmp_path)
    assert p.minted_name(_claude_row(), p.read_minted_memo(tmp_path)) == "agent-klabauter-1d"
    assert p.minted_name(_claude_row(sessionId="zz-other"), p.read_minted_memo(tmp_path)) != "agent-klabauter-1d"


def test_router_state_dir_is_the_router_dir_under_the_settings_home(monkeypatch, tmp_path):
    p = _protocol()
    monkeypatch.setattr(p, "settings_home", lambda: tmp_path)
    assert p.router_state_dir() == tmp_path / "unimatrix" / "router"


def test_record_minted_keeps_a_session_absent_from_the_rows_so_a_later_resume_maps_back(tmp_path):
    p = _protocol()
    p.record_minted(tmp_path, [_claude_row(name="agent-klabauter-1d", nameSource="derived")])
    assert p.record_minted(tmp_path, []) == {SID: "agent-klabauter-1d"}
    other = _claude_row(name="other-1", nameSource="derived", sessionId="zz-other")
    assert p.record_minted(tmp_path, [other]) == {SID: "agent-klabauter-1d", "zz-other": "other-1"}
    resumed = _claude_row(pid=999)
    assert p.minted_name(resumed, p.read_minted_memo(tmp_path)) == "agent-klabauter-1d"


def test_a_resumed_row_with_a_new_pid_keeps_the_same_minted_name():
    p = _protocol()
    assert p.minted_name(_claude_row(pid=1)) == p.minted_name(_claude_row(pid=2)) == "agent-klabauter-2cb8"


def test_record_minted_caps_the_memo_and_evicts_the_oldest_recorded(tmp_path, monkeypatch):
    p = _protocol()
    monkeypatch.setattr(p, "MINTED_MEMO_MAX_ENTRIES", 3)
    for i in range(5):
        p.record_minted(tmp_path, [_claude_row(name=f"repo-{i}", nameSource="derived", sessionId=f"sid-{i}")])
    assert list(p.read_minted_memo(tmp_path)) == ["sid-2", "sid-3", "sid-4"]


def _row(name, same_box=True, live=True, stale=False):
    return {"name": name, "same_box": same_box, "live": live, "stale": stale}


def test_suggest_transposed_letter_and_missing_suffix_are_close():
    rows = [_row("agent-klabauter-74f4"), _row("agent-klabauter"), _row("agent-klabauter-7f"), _row("unrelated-session")]
    assert addressing.suggest("agent-klabauter-7f44", rows) == [
        "agent-klabauter-74f4", "agent-klabauter-7f", "agent-klabauter"]


def test_suggest_cutoff_pins_both_sides():
    rows = [_row("agent-klabauter-7g5"), _row("agent-klabauter-9a77"), _row("example-retrieval-repo-7f44"), _row("project-mak")]
    assert addressing.suggest("agent-klabauter-7f44", rows) == ["agent-klabauter-7g5"]


def test_suggest_is_case_insensitive_and_orders_ties_by_name():
    assert addressing.suggest("ALPHA-AB", [_row("Beta-aa"), _row("alpha-aa")]) == ["alpha-aa"]
    assert addressing.suggest("Gamma-1", [_row("GAMMA-1x"), _row("GAMMA-1y")]) == ["GAMMA-1x", "GAMMA-1y"]


def test_suggest_drops_other_box_dead_stale_malformed_and_duplicates_and_honours_limit():
    rows = [_row("proj-a1", same_box=False), _row("proj-a2", live=False), _row("proj-a3", stale=True),
            _row("proj-a4"), _row("proj-a4"), "junk", {"name": 5}, {"name": "proj-a5", "same_box": True, "live": True}]
    assert addressing.suggest("proj-a9", rows) == ["proj-a4", "proj-a5"]
    assert addressing.suggest("proj-a9", rows, limit=1) == ["proj-a4"]
    assert addressing.suggest("proj-a9", rows, limit=0) == []


@pytest.mark.parametrize("name", ["", None, 3])
def test_suggest_bad_name_or_no_close_row_gives_empty(name):
    assert addressing.suggest(name, [_row("agent-klabauter")]) == []
    assert addressing.suggest("qqqqzzzzxxxx", [_row("agent-klabauter-7f44")]) == []
