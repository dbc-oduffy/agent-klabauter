"""A halted run records, per withheld path, HEAD plus only its own LF change: the blob a hand land commits."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.ops.dispatch_emit import halt_refire, halted_record_commit, kept_work, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    repo,
)
from coordinator_core.ops.dispatch_emit import terminal_commit

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SHARED = "src/shared.py"
RECORD = f"{RECORD_DIR_ROOT}/{RUN}"


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _put(root, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _halted_run(root, *, pre: bytes, tree: bytes) -> None:
    """HEAD holds ``line1..10``; the run staged against ``pre`` (uncommitted peer dirt) and the tree
    holds ``tree``; the marker withholds SHARED."""
    _put(root, SHARED, _text({}))
    _git(["add", SHARED], root)
    _git(["commit", "-q", "-m", "shared"], root)
    _put(root, SHARED, pre)
    blob = _git(["hash-object", "-w", "--no-filters", SHARED], root).strip()
    _put(root, SHARED, tree)
    _put(root, f"{RECORD}/halted.json", json.dumps({
        "status": "halted", "halted": "ledger-check",
        "run_artifacts": {"withheld": {SHARED: "halt-record-only"}},
    }).encode("utf-8"))
    _put(root, f"{RECORD}/manifest.json", json.dumps({"rows": [], "write_baseline": {SHARED: blob}}).encode("utf-8"))


def _land_only(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def _recorded(root) -> dict:
    return json.loads((root / RECORD / halt_refire.WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))


def _blob(root, sha: str) -> bytes:
    kind, data = read_object(resolve_git_common_dir(root), sha)
    assert kind == "blob"
    return data


def test_a_peer_dirty_crlf_withheld_path_records_head_plus_only_the_runs_lf_hunk(repo) -> None:
    peer = _text({2: "PEER"})
    own_crlf = _text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n")
    _halted_run(repo, pre=peer, tree=own_crlf)

    out = _land_only(repo)

    assert SHARED in out["withheld"]
    doc = _recorded(repo)
    image = _blob(repo, doc["paths"][SHARED]["blob"])
    assert image == _text({8: "OWN"})
    assert b"\r" not in image and b"PEER" not in image
    assert (repo / SHARED).read_bytes() == own_crlf


def _record_directly(root) -> list:
    paths: list = []
    halted_record_commit._record_withheld_own_delta(root, RECORD, {SHARED: "halt-record-only"}, paths, RUN)
    return paths


def _journal(root, *entries) -> None:
    for old, new in entries:
        own_edit_journal.append(root / RECORD, SHARED, "edit", old, new)


def test_a_journaled_hunk_over_a_head_equal_baseline_records_only_that_hunk_not_the_peer_hunk(repo) -> None:
    peer_and_own = _text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n")
    _halted_run(repo, pre=_text({}), tree=peer_and_own)
    _journal(repo, ("line8", "OWN"))

    paths = _record_directly(repo)

    assert paths == [f"{RECORD}/{halt_refire.WITHHELD_OWN_DELTA_FILE}"]
    assert _blob(repo, _recorded(repo)["paths"][SHARED]["blob"]) == _text({8: "OWN"})


def test_a_two_thousand_five_hundred_line_path_records_a_blob_not_unlandable(repo) -> None:
    head = "".join(f"line{i}\n" for i in range(2500)).encode("utf-8")
    _put(repo, SHARED, head)
    _git(["add", SHARED], repo)
    _git(["commit", "-q", "-m", "big"], repo)
    own = head.replace(b"line1200\n", b"OWN\n")
    _put(repo, SHARED, own.replace(b"line5\n", b"PEER\n"))
    _put(repo, f"{RECORD}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode("utf-8"))
    _journal(repo, ("line1200\n", "OWN\n"))

    _record_directly(repo)

    doc = _recorded(repo)
    assert "unlandable" not in doc
    assert _blob(repo, doc["paths"][SHARED]["blob"]) == own


def test_a_journaled_edit_whose_new_text_is_absent_from_the_worktree_is_not_replayed(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    _journal(repo, ("line8", "OWN"), ("line3", "REJECTED"))

    _record_directly(repo)

    assert _blob(repo, _recorded(repo)["paths"][SHARED]["blob"]) == _text({8: "OWN"})


def test_a_no_journal_path_whose_baseline_equals_head_is_unlandable_never_the_worktree_image(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({2: "PEER", 8: "OWN"}))

    _record_directly(repo)

    doc = _recorded(repo)
    assert doc["unlandable"] == [SHARED]
    assert SHARED not in doc["paths"]


def test_a_run_hunk_colliding_with_head_names_the_path_unlandable_and_records_no_blob(repo) -> None:
    # The run rewrote line 2 over a pre that differs from HEAD on that same line: no clean delta exists.
    _halted_run(repo, pre=_text({2: "PEER"}), tree=_text({2: "OWN"}))

    _record_directly(repo)

    doc = _recorded(repo)
    assert doc["unlandable"] == [SHARED]
    assert SHARED not in doc["paths"]


def test_a_refire_that_finds_nothing_to_commit_still_leaves_the_own_delta_record(repo) -> None:
    _halted_run(repo, pre=_text({2: "PEER"}), tree=_text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n"))
    _land_only(repo)
    rel = f"{RECORD}/{halt_refire.WITHHELD_OWN_DELTA_FILE}"
    # The record landed without its own delta (an earlier engine); the refire has no new bytes to land.
    (repo / rel).unlink()
    assert not (repo / rel).exists()

    out = _land_only(repo)

    assert not out.get("error")
    assert (repo / rel).is_file()
    assert SHARED in _recorded(repo)["paths"]
    assert out["nothing_to_commit"] is True
    assert "withheld_own_delta" not in out
    assert out["withheld_own_delta_receipt"] == {"receipt": "unavailable", "reason": "not staged in the halt commit"}


def test_a_no_op_refire_with_the_own_delta_already_recorded_still_names_it(repo) -> None:
    _halted_run(repo, pre=_text({2: "PEER"}), tree=_text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n"))
    _land_only(repo)
    rel = f"{RECORD}/{halt_refire.WITHHELD_OWN_DELTA_FILE}"
    assert (repo / rel).is_file()

    out = _land_only(repo)

    assert not out.get("error")
    assert out["nothing_to_commit"] is True
    assert "withheld_own_delta" not in out
    assert out["withheld_own_delta_receipt"] == {"receipt": "unavailable", "reason": "not staged in the halt commit"}
    assert (repo / rel).is_file()
    assert SHARED in out["withheld"]


def _record_withheld(root, withheld: dict, own=()) -> dict:
    paths: list = []
    halted_record_commit._record_withheld_own_delta(root, RECORD, withheld, paths, RUN, own=own)
    return _recorded(root)


def test_a_withheld_new_file_off_the_run_baseline_records_its_whole_post_image(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({}))
    fresh = "src/fresh_product.py"
    _put(repo, fresh, b"print('own')\r\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", fresh: "run-dirt-uncommitted"}, own=[fresh])

    assert _blob(repo, doc["paths"][fresh]["blob"]) == b"print('own')\n"
    assert fresh not in doc.get("unlandable", [])


def test_a_recorded_own_delta_carries_the_head_blob_it_was_built_on_and_null_for_a_new_file(repo) -> None:
    _halted_run(repo, pre=_text({2: "PEER"}), tree=_text({2: "PEER", 8: "OWN"}))
    head_blob = _git(["rev-parse", f"HEAD:{SHARED}"], repo).strip()
    _land_only(repo)

    assert _recorded(repo)["paths"][SHARED]["base"] == head_blob


def test_a_recorded_new_file_own_delta_has_a_null_base(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({}))
    fresh = "src/fresh_base.py"
    _put(repo, fresh, b"print('own')\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", fresh: "run-dirt-uncommitted"}, own=[fresh])

    assert doc["paths"][fresh]["base"] is None


def _record_base_at_head(root) -> None:
    base = _git(["rev-parse", "HEAD"], root).strip()
    _put(root, f"{RECORD}/halted.json", json.dumps({
        "status": "halted", "halted": "ledger-check", "run_base_sha": base,
        "run_artifacts": {"withheld": {SHARED: "halt-record-only"}},
    }).encode("utf-8"))


def test_a_base_absent_file_no_record_names_as_own_is_the_runs_whole_image_not_unlandable(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    _record_base_at_head(repo)
    fresh = "src/review_fix_created.py"
    _put(repo, fresh, b"print('fix')\r\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", fresh: "run-dirt-uncommitted"})

    assert _blob(repo, doc["paths"][fresh]["blob"]) == b"print('fix')\n"
    assert fresh not in doc.get("unlandable", [])
    assert fresh not in doc.get("excluded", {})


def test_a_base_absent_file_a_sibling_claimed_stays_excluded(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    _record_base_at_head(repo)
    theirs = "src/sibling_created.py"
    _put(repo, theirs, b"x\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", theirs: "sibling-claimed"})

    assert theirs not in doc["paths"]
    assert doc["excluded"] == {theirs: "sibling-claimed"}


def test_a_base_present_unattributed_file_stays_excluded_when_the_base_is_known(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    peer = "src/peer_tracked.py"
    _put(repo, peer, b"a\n")
    _git(["add", peer], repo)
    _git(["commit", "-q", "-m", "peer"], repo)
    _record_base_at_head(repo)
    _put(repo, peer, b"a\npeer\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", peer: "run-dirt-uncommitted"})

    assert peer not in doc["paths"]
    assert peer in doc["excluded"]


def test_an_own_dirty_new_file_neither_withheld_nor_landing_is_still_recorded(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({}))
    fresh = "src/own_only_product.py"
    _put(repo, fresh, b"print('own')\r\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only"}, own=[fresh])

    assert _blob(repo, doc["paths"][fresh]["blob"]) == b"print('own')\n"


def test_an_own_path_that_is_landing_is_not_recorded_as_withheld_delta(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    fresh = "src/own_landing.py"
    _put(repo, fresh, b"x\n")
    paths = [fresh]

    halted_record_commit._record_withheld_own_delta(repo, RECORD, {SHARED: "halt-record-only"}, paths, RUN, own=[fresh])

    assert fresh not in _recorded(repo)["paths"]


def test_a_withheld_head_file_off_the_run_baseline_is_named_unlandable(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    other = "src/tracked_other.py"
    _put(repo, other, b"a\n")
    _git(["add", other], repo)
    _git(["commit", "-q", "-m", "other"], repo)
    _put(repo, other, b"a\nb\n")
    _journal(repo, ("line8", "OWN"))

    doc = _record_withheld(repo, {SHARED: "halt-record-only", other: "run-dirt-uncommitted"}, own=[other])

    assert other in doc["unlandable"]
    assert other not in doc["paths"]
    assert SHARED in doc["paths"]


def test_run_state_paths_are_not_recorded_as_withheld_product(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    state = "state/warp/ask-x/run.json"
    _put(repo, state, b"{}\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", state: "halt-record-only"})

    assert state not in doc["paths"] and state not in doc.get("unlandable", [])


SIB_RUN = "ask-20261015T000009-cccccc"
SIB_RECORD = f"{RECORD_DIR_ROOT}/{SIB_RUN}"
OWN_ONLY = ("src/own_a.py", "src/own_b.py")
SIB_ONLY = ("plans/sibling_plan.md", "tests/sibling_test.py")


def _two_sibling_worktree(root) -> tuple:
    """One shared worktree dirtied by both runs; each run's manifest baselines its own declared writes
    plus the shared path. Returns the (withheld, kept) sets BOTH runs see, the shared-tree view."""
    for rel in (*OWN_ONLY, *SIB_ONLY, SHARED):
        _put(root, rel, b"seed\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    head_blob = _git(["hash-object", "-w", "--no-filters", SHARED], root).strip()
    for rel in (*OWN_ONLY, *SIB_ONLY):
        _put(root, rel, b"seed\nchanged\n")
    _put(root, SHARED, b"seed\nshared-change\n")
    seed = _git(["rev-parse", "HEAD:src/own_a.py"], root).strip()
    for run, record, mine in ((RUN, RECORD, OWN_ONLY), (SIB_RUN, SIB_RECORD, SIB_ONLY)):
        baseline = {p: seed for p in mine}
        baseline[SHARED] = head_blob
        _put(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}).encode("utf-8"))
        for p in mine:
            own_edit_journal.append(root / record, p, "edit", "seed", "seed\nchanged")
    everything = [*OWN_ONLY, *SIB_ONLY, SHARED]
    return {p: "halt-record-only" for p in everything}, everything


def test_two_concurrent_sibling_runs_each_record_only_their_own_paths_and_name_the_rest(repo) -> None:
    withheld, kept = _two_sibling_worktree(repo)
    for run, record, mine, theirs in ((RUN, RECORD, OWN_ONLY, SIB_ONLY), (SIB_RUN, SIB_RECORD, SIB_ONLY, OWN_ONLY)):
        halted_record_commit._record_withheld_own_delta(
            repo, record, dict(withheld), [], run, kept=kept, own=mine,
        )
        doc = json.loads((repo / record / halt_refire.WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
        assert set(mine) <= set(doc["paths"])
        assert not set(theirs) & set(doc["paths"])
        assert set(theirs) <= set(doc["excluded"])
        assert not set(mine) & set(doc["excluded"])


def test_a_path_with_no_own_record_baseline_or_journal_is_excluded_and_named_never_recorded(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    stray = "src/stray.py"
    _put(repo, stray, b"x\n")

    doc = _record_withheld(repo, {SHARED: "halt-record-only", stray: "sibling-claimed"})

    assert stray not in doc["paths"]
    assert doc["excluded"] == {stray: "sibling-claimed"}


def test_the_halt_em_rule_names_the_own_delta_record_not_the_raw_blob() -> None:
    rule = halt_refire.EM_ACTION_AFTER_HALT_RULE

    assert halt_refire.WITHHELD_OWN_DELTA_FILE in rule


def test_a_sibling_claimed_withhold_is_excluded_even_when_the_run_baseline_holds_the_path(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    peer = "plans/sibling_plan.md"
    _put(repo, peer, b"seed\n")
    _git(["add", peer], repo)
    _git(["commit", "-q", "-m", "peer"], repo)
    _put(repo, peer, b"seed\nsibling\n")
    manifest = json.loads((repo / RECORD / "manifest.json").read_text(encoding="utf-8"))
    manifest["write_baseline"][peer] = _git(["rev-parse", f"HEAD:{peer}"], repo).strip()
    _put(repo, f"{RECORD}/manifest.json", json.dumps(manifest).encode("utf-8"))
    _journal(repo, ("line8", "OWN"))

    doc = _record_withheld(repo, {SHARED: "halt-record-only", peer: "sibling-claimed"})

    assert peer not in doc["paths"]
    assert doc["excluded"] == {peer: "sibling-claimed"}
    assert SHARED in doc["paths"]


def _halt_marker(root, record: str, withheld: dict) -> None:
    _put(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "ledger-check", "run_artifacts": {"withheld": withheld},
    }).encode("utf-8"))


def _land_run(root, run: str) -> dict:
    return terminal_commit._handler({"run_id": run, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def _own_delta(root, record: str) -> dict:
    return json.loads((root / record / halt_refire.WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))


def test_two_concurrent_sibling_runs_landing_through_the_halted_record_entry_each_record_only_their_own(
    repo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    withheld, _kept = _two_sibling_worktree(repo)
    owners = {**{p: RUN for p in OWN_ONLY}, **{p: SIB_RUN for p in SIB_ONLY}}
    for record in (RECORD, SIB_RECORD):
        _halt_marker(repo, record, {p: "run-dirt-uncommitted" for p in withheld})
    current: dict = {}
    monkeypatch.setattr(
        sibling_claims, "sibling_run_claims",
        lambda root, rid, paths, **_kw: {p: owners[p] for p in paths if p in owners and owners[p] != current["run"]},
    )

    for run, record, mine, theirs in ((RUN, RECORD, OWN_ONLY, SIB_ONLY), (SIB_RUN, SIB_RECORD, SIB_ONLY, OWN_ONLY)):
        current["run"] = run
        out = _land_run(repo, run)

        assert not out.get("error"), out
        doc = _own_delta(repo, record)
        assert set(mine) <= set(doc["paths"])
        assert not set(theirs) & set(doc["paths"])
        assert not set(theirs) & set(doc.get("unlandable", []))
        assert set(theirs) <= set(doc["excluded"])
        assert not set(mine) & set(doc["excluded"])


EXCL_OWN = "src/exclusive_own.py"
EXCL_SIB = "plans/exclusive_sibling.md"


def _exclusive_pair_worktree(root) -> None:
    """Each run's exclusive path is a new file with no baseline and no journal; only the run's own halt
    marker names it as its own product. Both paths sit dirty in the one shared worktree, and each run's
    ``kept.json`` carries the other's path, the shared-tree view."""
    _put(root, EXCL_OWN, b"own\n")
    _put(root, EXCL_SIB, b"sibling\n")
    for record, mine, theirs in ((RECORD, EXCL_OWN, EXCL_SIB), (SIB_RECORD, EXCL_SIB, EXCL_OWN)):
        _put(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode("utf-8"))
        _halt_marker(root, record, {mine: "halt-unowned-product"})
        _put(root, f"{record}/kept.json", json.dumps({
            "chunks": {}, "post_checkpoint": {theirs: kept_work.blob_sha((root / theirs).read_bytes())},
        }).encode("utf-8"))


def _assert_exclusive_only(root, run: str, record: str, mine: str, theirs: str) -> None:
    doc = _own_delta(root, record)
    assert mine in doc["paths"], (run, doc)
    assert theirs not in doc["paths"]
    assert theirs in doc["excluded"]
    assert mine not in doc.get("excluded", {})


def test_two_sibling_runs_landing_default_arguments_each_keep_their_exclusive_declared_path(repo) -> None:
    _exclusive_pair_worktree(repo)

    for run, record, mine, theirs in ((RUN, RECORD, EXCL_OWN, EXCL_SIB), (SIB_RUN, SIB_RECORD, EXCL_SIB, EXCL_OWN)):
        out = _land_run(repo, run)

        assert not out.get("error"), out
        _assert_exclusive_only(repo, run, record, mine, theirs)


def test_two_sibling_runs_relanding_with_nothing_to_commit_each_keep_their_exclusive_declared_path(repo) -> None:
    _exclusive_pair_worktree(repo)
    for run in (RUN, SIB_RUN):
        _land_run(repo, run)

    for run, record, mine, theirs in ((RUN, RECORD, EXCL_OWN, EXCL_SIB), (SIB_RUN, SIB_RECORD, EXCL_SIB, EXCL_OWN)):
        out = _land_run(repo, run)

        assert out.get("nothing_to_commit") is True, out
        _assert_exclusive_only(repo, run, record, mine, theirs)


@pytest.mark.parametrize(
    ("run", "record", "mine", "theirs"),
    [(RUN, RECORD, EXCL_OWN, EXCL_SIB), (SIB_RUN, SIB_RECORD, EXCL_SIB, EXCL_OWN)],
)
def test_a_sibling_run_recovering_from_blob_drift_keeps_its_exclusive_declared_path_and_excludes_the_other(
    repo, monkeypatch: pytest.MonkeyPatch, run: str, record: str, mine: str, theirs: str,
) -> None:
    _exclusive_pair_worktree(repo)
    _halt_marker(repo, record, {mine: "halt-record-only"})
    real = halted_record_commit._commit_v2_retrying_ref_cas
    drifted: list = []

    def drift_once(worktree_root, repo_root, params):
        if not drifted:
            drifted.append(mine)
            return {"refused": "blob-drift", "blob_drift": [{"path": mine}]}
        return real(worktree_root, repo_root, params)

    monkeypatch.setattr(halted_record_commit, "_commit_v2_retrying_ref_cas", drift_once)

    out = _land_run(repo, run)

    assert drifted == [mine]
    assert out["withheld"][mine] == "blob-drift"
    _assert_exclusive_only(repo, run, record, mine, theirs)
