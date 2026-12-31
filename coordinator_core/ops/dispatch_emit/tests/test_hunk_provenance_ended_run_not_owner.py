"""The landing run's own print and journal are read before a peer is named; an ended run is named only
while its recorded hunks are in the tree."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, peer_hunk_gate, sibling_claims
from coordinator_core.ops.dispatch_emit import run_token, run_write_prints, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit import release_halted_path as rhp
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PATH = "src/long.py"
ME = "ask-20261222T000000-aaaaaa"
PEER = "ask-20261101T000000-bbbbbb"


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 830)).encode()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags())


def _commit(root: Path, data: bytes) -> None:
    (root / PATH).write_bytes(data)
    _git(root, "add", PATH)
    _git(root, "commit", "-q", "-m", "c")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    _commit(tmp_path, _text())
    return tmp_path


def _store(root: Path, data: bytes) -> str:
    return git_objects.write_object(git_dir.resolve_git_common_dir(root), b"blob", data)


def _write(root: Path, run: str, name: str, doc: object) -> None:
    rdir = root / "state" / "warp" / run
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / name).write_text(json.dumps(doc), encoding="utf-8")


def _stage(root: Path, *, baseline: bytes, tree: bytes, dirty: bool = False, snapshot: bool = True) -> None:
    sha = _store(root, baseline)
    _write(root, ME, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: sha}})
    if snapshot:
        _write(root, ME, "stage-dirt.json", {"schema": 3, "marker_ns": 1, "pre_stage": {PATH: sha} if dirty else {}})
    (root / PATH).write_bytes(tree)


def _print(root: Path, data: bytes) -> None:
    _write(root, ME, "write_prints.json", {PATH: _store(root, data)})


def _journal(root: Path, *lines: tuple) -> None:
    for number, new in lines:
        own_edit_journal.append(root / "state" / "warp" / ME, PATH, "edit", f"line{number}\n", f"{new}\n")


def _peer(root: Path, status: str, kept: bytes | None) -> None:
    _write(root, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})
    _write(root, PEER, "halted.json", {"status": status, "run_id": PEER, "run_artifacts": {"withheld": {PATH: "halt-record-only"}}})
    if kept is not None:
        _write(root, PEER, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(root, kept)}}}, "plan_gate": None})


def _verdict(root: Path) -> tuple:
    settled: dict = {}
    found = hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=[], settled=settled)
    return found, settled


OWN = {100: "own100", 600: "own600"}


def test_a_clean_file_matching_its_print_is_owned_whole_over_a_resumed_peer(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    _print(repo, _text(OWN))
    _peer(repo, "resumed", _text({400: "peer400"}))

    assert hp.owned_whole(repo, ME, PATH)
    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})
    assert _verdict(repo) == ([], {})


def test_a_dirty_at_stage_file_is_not_whole_and_its_print_credits_nothing(repo):
    dirty = {300: "foreign300"}
    _stage(repo, baseline=_text(dirty), tree=_text({**dirty, **OWN}), dirty=True)
    _print(repo, _text({**dirty, **OWN}))
    _journal(repo, (100, "own100"), (600, "own600"))

    assert not hp.owned_whole(repo, ME, PATH)
    _found, settled = _verdict(repo)
    assert settled[PATH]["lines"] == "300,1"


def test_a_missing_snapshot_is_unknown_not_clean(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN), snapshot=False)
    _print(repo, _text(OWN))

    assert not hp.owned_whole(repo, ME, PATH)
    advisories: list = []
    hp.unproduced_hunks(repo, ME, [PATH], own_plan=None, advisories=advisories, settled={})
    assert [a["path"] for a in advisories] == [PATH]


def test_head_moved_on_the_path_leaves_the_journal_to_decide(repo):
    _stage(repo, baseline=_text(), tree=_text({300: "committed300"}))
    _commit(repo, _text({300: "committed300"}))
    tree = _text({300: "committed300", 450: "foreign450", **OWN})
    (repo / PATH).write_bytes(tree)
    _print(repo, tree)
    _journal(repo, (100, "own100"), (600, "own600"))

    assert not hp.owned_whole(repo, ME, PATH)
    _found, settled = _verdict(repo)
    assert settled[PATH]["lines"] == "450,1"


def test_a_journal_covering_part_of_the_hunks_settles_to_its_own(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    _journal(repo, (100, "own100"))

    found, settled = _verdict(repo)

    assert found == []
    assert settled[PATH]["owner"] == hp.UNKNOWN_OWNER and settled[PATH]["lines"] == "600,1"


@pytest.mark.parametrize("in_tree", [True, False])
def test_an_ended_run_is_named_only_while_its_hunk_is_in_the_tree(repo, in_tree):
    peer_hunk = {400: "peer400"} if in_tree else {}
    _stage(repo, baseline=_text(), tree=_text({**OWN, **peer_hunk}))
    _peer(repo, "resumed", _text({400: "peer400"}))

    assert (hp._resumed_holder(repo, ME, PATH) == PEER) is in_tree


@pytest.mark.parametrize("status", ["resumed", "halted"])
def test_lines_committed_after_an_ended_run_are_not_read_as_its_hunk(repo, status):
    """The owner's hunks are against the blob it started from, not today's HEAD."""
    _write(repo, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: _store(repo, _text())}})
    _write(repo, PEER, "halted.json", {"status": status, "run_id": PEER})
    _write(repo, PEER, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(repo, _text({400: "peer400"}))}}}, "plan_gate": None})
    later = "".join(f"line{i}\n" for i in range(1, 830)).replace("line700\n", "line700\nlater_a\nlater_b\n")
    _commit(repo, later.encode())
    (repo / PATH).write_bytes(later.replace("later_a\n", "").encode())

    assert not hp.owner_hunks_present(repo, PEER, PATH)

    (repo / PATH).write_bytes(later.replace("line400\n", "peer400\n").encode())
    assert hp.owner_hunks_present(repo, PEER, PATH)


@pytest.mark.parametrize("in_tree", [True, False])
def test_every_owner_lookup_drops_an_ended_run_whose_hunk_left_the_tree(repo, monkeypatch, in_tree):
    peer_hunk = {400: "peer400"} if in_tree else {}
    _stage(repo, baseline=_text(), tree=_text({**OWN, **peer_hunk}))
    _peer(repo, "halted", _text({400: "peer400"}))
    monkeypatch.setattr(hp, "_co_owner_live", lambda *a: True)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, PEER)])
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **k: {PATH: PEER})

    assert hp._owners(repo, ME, PATH, None) == ([PEER] if in_tree else [])
    assert (hp._halted_holder(repo, ME, None, PATH) == PEER) is in_tree


@pytest.mark.parametrize("present", [True, False])
def test_the_parked_holder_needs_the_owner_hunks_too(repo, monkeypatch, present):
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: [PEER])
    monkeypatch.setattr(warp_run_deliverable, "_halted", lambda *a: False)
    monkeypatch.setattr(hp, "_own_chain", lambda *a: False)
    monkeypatch.setattr(hp, "_inv", lambda *a: SimpleNamespace(kept=lambda rid: [PATH]))
    monkeypatch.setattr(hp, "_co_owner_live", lambda *a: True)
    monkeypatch.setattr(hp, "peer_hunks_present", lambda *a: True)
    monkeypatch.setattr(hp, "_non_live", lambda *a: True)
    monkeypatch.setattr(hp, "owner_hunks_present", lambda *a: present)

    assert (hp._parked_holder(repo, ME, None, PATH) == PEER) is present


def test_a_halted_holder_with_no_blob_record_is_still_named_and_a_resumed_one_is_not(repo):
    _peer(repo, "halted", None)
    assert hp.owner_hunks_present(repo, PEER, PATH)
    assert rhp.release_call(repo, PEER, PATH).startswith(f'dispatch.release_halted_path {{"run_id": "{PEER}"')

    _peer(repo, "resumed", None)
    assert not hp.owner_hunks_present(repo, PEER, PATH)
    assert rhp.release_call(repo, PEER, PATH) is None


def test_a_finding_naming_a_halted_holder_carries_its_release_call(repo, monkeypatch):
    foreign = {300: "foreign300"}
    _stage(repo, baseline=_text(foreign), tree=_text({**foreign, 310: "own310"}), dirty=True)
    _peer(repo, "halted", None)
    monkeypatch.setattr(hp, "_owners", lambda *a: [PEER])

    found = hp.unproduced_hunks(repo, ME, [PATH], own_plan=None)

    assert len(found) == 1
    call = rhp.release_call(repo, PEER, PATH)
    assert f"; release with {call}; probable owner {PEER}" in found[0].detail
    assert found[0].detail.endswith(f"probable owner {PEER}")


@pytest.mark.parametrize("broken", [True, False])
def test_a_swallowed_attribution_error_is_named_and_a_clean_one_is_silent(repo, monkeypatch, capsys, broken):
    _stage(repo, baseline=_text(), tree=_text({326: "mine"}))
    _journal(repo, (326, "mine"))
    if broken:
        def boom(*_args):
            raise TimeoutError("write-object overran")

        monkeypatch.setattr(hp, "_settled_blob", boom)
    got = hp.attribute_run_hunks(repo, ME, PATH)
    assert (got is None) is broken
    assert ("TimeoutError: write-object overran" in capsys.readouterr().err) is broken


def test_the_replay_pins_the_cold_route_to_the_clone_and_leaves_the_warm_env(tmp_path):
    from coordinator_core.benchmarks import ended_run_hunk_owner_replay as replay

    source = Path(replay.__file__).resolve().parents[2]
    env = replay._pin_cold_route(source, tmp_path, {"COORDINATOR_WARM": "1"})
    assert env == {"COORDINATOR_WARM": "1", "COORDINATOR_ENGINE_ROOT": str(tmp_path)}
    assert (tmp_path / "coordinator" / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py").is_file()


def _coarse_not_committed_whole(root: Path) -> None:
    """`OWN` spans more than the match bound, so attribution is unreadable: the path must not land whole."""
    advisories: list = []
    settled: dict = {}
    found = hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=advisories, settled=settled)
    assert found or PATH in settled
    assert not advisories


def test_a_dropped_print_is_not_credited_again_by_the_next_write(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    run_write_prints.record(repo, ME, [PATH])
    (repo / PATH).write_bytes(_text({**OWN, 400: "peer400"}))
    run_write_prints.drop(repo, ME, PATH)
    (repo / PATH).write_bytes(_text({**OWN, 400: "peer400", 500: "own500"}))
    run_write_prints.record(repo, ME, [PATH])

    assert not hp.owned_whole(repo, ME, PATH)
    assert hp.attribute_run_hunks(repo, ME, PATH)["own"] == ""
    _coarse_not_committed_whole(repo)


def test_an_unreadable_print_ledger_credits_nothing(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    _print(repo, _text(OWN))
    (repo / "state" / "warp" / ME / "print_log.jsonl").write_bytes(b"not json\n")

    assert not hp.owned_whole(repo, ME, PATH)


def _other(root: Path, *, prints: bytes | None = None, journal: tuple = ()) -> None:
    _write(root, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: _store(root, _text())}})
    if prints is not None:
        _write(root, PEER, "write_prints.json", {PATH: _store(root, prints)})
    for number, new in journal:
        own_edit_journal.append(root / "state" / "warp" / PEER, PATH, "edit", f"line{number}\n", f"{new}\n")


@pytest.mark.parametrize("record", [{"prints": _text({400: "peer400"})}, {"journal": ((400, "peer400"),)}])
def test_the_runs_print_does_not_outrank_a_peers_record(repo, record):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo, **record)

    assert not hp.owned_whole(repo, ME, PATH)
    _coarse_not_committed_whole(repo)
    split, unsettled = hp.peer_split(repo, ME, [PATH])
    assert {**split, **unsettled}[PATH]["owner"] == PEER


@pytest.mark.parametrize("record", [{"prints": _text({400: "peer400"})}, {"journal": ((400, "peer400"),)}])
@pytest.mark.parametrize("in_tree", [True, False])
def test_a_dead_peer_with_only_write_records_is_evidence_while_its_hunk_is_in_the_tree(repo, monkeypatch, record, in_tree):
    monkeypatch.setattr(hp, "_non_live", lambda *a: True)
    tree = _text({**OWN, **({400: "peer400"} if in_tree else {})})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo, **record)

    assert hp.owner_hunks_present(repo, PEER, PATH) is in_tree
    assert hp.owned_whole(repo, ME, PATH) is not in_tree


def test_a_registry_surface_print_credits_nothing(repo, monkeypatch):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    _print(repo, _text(OWN))
    assert hp._print_standing(repo, ME, PATH) == (True, True)

    monkeypatch.setattr(hp, "_is_registry_surface", lambda path: True)

    assert hp._print_standing(repo, ME, PATH) == (False, False)


@pytest.mark.parametrize("remains", [True, False])
def test_an_ended_run_is_held_while_part_of_its_block_remains(repo, remains):
    block = {400: "peer_a\npeer_b\npeer_c"}
    _peer(repo, "resumed", _text(block))
    (repo / PATH).write_bytes(_text({400: "peer_a\nedited_by_me\npeer_c"} if remains else {400: "mine_only"}))

    assert hp.owner_hunks_present(repo, PEER, PATH) is remains
    assert hp.peer_hunks_present(repo, PEER, PATH) is remains


@pytest.mark.parametrize("name,doc", [
    ("kept.json", {"chunks": []}),
    ("kept.json", {"chunks": {"C1": {"paths": []}}}),
    ("withheld-prints.json", {PATH: 7}),
    ("withheld-own-delta.json", {"paths": []}),
])
def test_a_malformed_record_holds(repo, name, doc):
    _write(repo, PEER, name, doc)

    assert hp.owner_hunks_present(repo, PEER, PATH)


@pytest.mark.parametrize("failure", [None, "scan", "read"])
def test_a_failed_stage_capture_is_not_read_as_clean(repo, monkeypatch, failure):
    _stage(repo, baseline=_text(), tree=_text(OWN), snapshot=False)
    record = repo / "state" / "warp" / ME
    if failure == "scan":
        monkeypatch.setattr(stage_dirt_snapshot, "_stat_touched", lambda *a: None)
    if failure == "read":
        from coordinator_core import atomic_replace

        real = atomic_replace.atomic_write_bytes

        def refuse_blobs(path, data):
            if "stage-dirt-blobs" in str(path):
                raise OSError("disk full")
            return real(path, data)

        monkeypatch.setattr(atomic_replace, "atomic_write_bytes", refuse_blobs)
    stage_dirt_snapshot.write_snapshot(repo, record)

    assert (stage_dirt_snapshot.clean_at_stage(record, PATH) is True) is False


@pytest.mark.parametrize("raw", ['{"chunks": []}', "not json"])
def test_a_malformed_kept_record_holds_a_halted_holders_path(repo, raw):
    (repo / "state" / "warp" / PEER).mkdir(parents=True)
    (repo / "state" / "warp" / PEER / "kept.json").write_text(raw, encoding="utf-8")

    assert hp.peer_hunks_present(repo, PEER, PATH)


GONE = "0" * 40


def _own_whole(root: Path) -> None:
    _stage(root, baseline=_text(), tree=_text(OWN))
    _print(root, _text(OWN))


def _peer_with_a_pruned_print(root: Path) -> None:
    _other(root)
    _write(root, PEER, "write_prints.json", {PATH: GONE})


def test_a_landed_peer_with_a_pruned_print_does_not_hold(repo):
    _own_whole(repo)
    _peer_with_a_pruned_print(repo)
    _write(repo, PEER, "halted.json", {"status": "landed", "run_id": PEER, "sha": "a" * 40})

    assert hp.owned_whole(repo, ME, PATH)


def test_a_landed_peer_is_not_evidence_even_when_its_block_reads(repo):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo, prints=_text({400: "peer400"}))
    _write(repo, PEER, "halted.json", {"status": "landed", "run_id": PEER, "sha": "a" * 40})

    assert hp._print_taint(repo, ME, PATH) is None


@pytest.mark.parametrize("pruned", ["print", "baseline"])
@pytest.mark.parametrize("live", [True, False])
def test_a_pruned_object_alone_holds_only_for_a_live_peer(repo, monkeypatch, live, pruned):
    monkeypatch.setattr(hp, "_non_live", lambda *a: not live)
    _own_whole(repo)
    if live:
        _live_token(repo)
    if pruned == "print":
        _peer_with_a_pruned_print(repo)
    else:
        _other(repo, prints=_text())
        _write(repo, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: GONE}})

    assert hp.owned_whole(repo, ME, PATH) is not live


def test_a_dead_peers_readable_block_holds_beside_a_pruned_baseline(repo, monkeypatch):
    monkeypatch.setattr(hp, "_non_live", lambda *a: True)
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo, prints=_text({400: "peer400"}))
    _write(repo, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}], "write_baseline": {PATH: GONE}})

    assert hp._print_taint(repo, ME, PATH) == PEER


@pytest.mark.parametrize("record", ["print_log", "kept", "withheld", "delta"])
def test_the_peer_scan_sees_every_record_of_a_peers_lines(repo, record):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo)
    blob = _store(repo, _text({400: "peer400"}))
    name, doc = {
        "kept": ("kept.json", {"chunks": {"C1": {"paths": {PATH: blob}}}, "plan_gate": None}),
        "withheld": ("withheld-prints.json", {PATH: blob}),
        "delta": ("withheld-own-delta.json", {"paths": {PATH: {"blob": blob}}}),
        "print_log": (None, None),
    }[record]
    if name:
        _live_token(repo)
        _write(repo, PEER, name, doc)
    else:
        run_write_prints.log_prints(repo, PEER, {PATH: blob})

    assert hp._print_taint(repo, ME, PATH) == PEER


def test_a_dropped_print_refusal_names_the_way_out_and_it_works(repo):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    run_write_prints.record(repo, ME, [PATH])
    run_write_prints.drop(repo, ME, PATH)

    found = hp.unproduced_hunks(repo, ME, [PATH], own_plan=None)
    assert "no release call clears" in found[0].detail and "commit the path by hand" in found[0].detail

    _commit(repo, tree)
    assert hp.unproduced_hunks(repo, ME, [PATH], own_plan=None) == []


def test_retest_owners_and_the_diverged_remedy_scan_the_records_once(repo, monkeypatch):
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, retest_targeted, upstream_behind

    seen: list = []

    def owned(*_a):
        seen.append(call_io_scope.scope_open())
        return True

    monkeypatch.setattr(hp, "owned_whole", owned)
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *a, **k: {})
    retest_targeted._co_tenant_owners(repo, ME, [f"{PATH}::t"])
    monkeypatch.setattr(upstream_behind, "_names", lambda *a: {PATH})
    monkeypatch.setattr(upstream_behind, "_dirty_paths", lambda *a, **k: {PATH}, raising=False)
    upstream_behind.diverged_remedy(repo, "HEAD", "origin/main", ME)

    assert seen and all(seen)


def test_a_co_tenant_entry_in_withheld_prints_is_not_a_malformed_record(repo):
    _stage(repo, baseline=_text(), tree=_text(OWN))
    _print(repo, _text(OWN))
    _peer(repo, "resumed", _text())
    _write(repo, PEER, "withheld-prints.json", {PATH: {"kind": "co_tenant", "owner": ME}})

    assert not hp.owner_hunks_present(repo, PEER, PATH)
    assert not hp.peer_hunks_present(repo, PEER, PATH)
    assert hp.owned_whole(repo, ME, PATH)


def _live_token(root: Path) -> None:
    run_token.mint(root, PEER, "s.mjs", marker=True, session_id=f"sess-{PEER}", sizing_rel=None)


def _without(number: int) -> bytes:
    return _text().replace(f"line{number}\n".encode(), b"")


@pytest.mark.parametrize("non_live", [True, False])
@pytest.mark.parametrize("added", ["", "    })", "---"])
def test_a_blank_or_punctuation_only_block_is_nobodys_evidence(repo, monkeypatch, non_live, added):
    monkeypatch.setattr(hp, "_non_live", lambda *a: non_live)
    tree = _text({**OWN, 400: f"line400\n{added}"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo, prints=_text({400: f"line400\n{added}"}))

    assert hp._print_taint(repo, ME, PATH) is None


@pytest.mark.parametrize("baseline", [True, False])
@pytest.mark.parametrize("non_live", [True, False])
def test_a_removal_only_block_holds_unless_the_peer_is_ended_with_no_baseline(repo, monkeypatch, non_live, baseline):
    monkeypatch.setattr(hp, "_non_live", lambda *a: non_live)
    tree = _without(400)
    _stage(repo, baseline=_text(), tree=tree)
    _other(repo, prints=_without(400))
    if not baseline:
        _write(repo, PEER, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})

    assert hp._write_record_holds(repo, PEER, PATH) is (baseline or not non_live)


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("name", ["kept.json", "withheld-prints.json", "withheld-own-delta.json"])
def test_the_scan_reads_kept_and_withheld_records_of_live_peers_only(repo, monkeypatch, live, name):
    monkeypatch.setattr(hp, "_non_live", lambda *a: not live)
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo)
    if live:
        _live_token(repo)
    blob = _store(repo, _text({400: "peer400"}))
    _write(repo, PEER, name, {
        "kept.json": {"chunks": {"C1": {"paths": {PATH: blob}}}, "plan_gate": None},
        "withheld-prints.json": {PATH: blob},
        "withheld-own-delta.json": {"paths": {PATH: {"blob": blob}}},
    }[name])

    assert (hp._print_taint(repo, ME, PATH) == PEER) is live


def test_a_halted_holders_kept_hunk_still_withholds_an_owned_whole_path_from_the_commit(repo):
    """The halted path does not go through the scan: `landable_under_hold` reads the holder's kept blobs."""
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _peer(repo, "halted", _text({400: "peer400"}))

    assert hp.owned_whole(repo, ME, PATH)
    assert hp.landable_under_hold(repo, ME, None, {PATH: PEER}) == set()


def test_a_released_halted_run_no_longer_taints_the_print(repo):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _peer(repo, "halted", None)
    _other(repo, prints=_text({400: "peer400"}))
    assert hp._print_taint(repo, ME, PATH) == PEER

    assert rhp.release_path(repo, PEER, PATH, "no longer protects it")["released"]

    assert hp._print_taint(repo, ME, PATH) is None


def test_a_pruned_print_of_a_run_with_no_session_and_no_token_does_not_hold(repo):
    _own_whole(repo)
    _peer_with_a_pruned_print(repo)

    assert not hp._non_live(repo, PEER)
    assert hp.owned_whole(repo, ME, PATH)


def test_a_halted_holder_with_only_withheld_prints_is_asked_before_the_print_is_credited(repo, monkeypatch):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _peer(repo, "halted", None)
    _write(repo, PEER, "withheld-prints.json", {PATH: _store(repo, _text({400: "peer400"}))})
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **k: {PATH: PEER})
    advisories: list = []
    settled: dict = {}

    found = hp.unproduced_hunks(repo, ME, [PATH], own_plan=None, advisories=advisories, settled=settled)

    assert found == [] and advisories == []
    assert settled[PATH]["owner"] == PEER


@pytest.mark.parametrize("route", ["peer_split", "no_advisories"])
def test_a_dead_co_declaring_run_with_only_kept_records_is_named_before_the_print_is_credited(repo, monkeypatch, route):
    tree = _text({**OWN, 400: "peer400"})
    _stage(repo, baseline=_text(), tree=tree)
    _print(repo, tree)
    _other(repo)
    _write(repo, PEER, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(repo, _text({400: "peer400"}))}}}, "plan_gate": None})
    monkeypatch.setattr(hp, "_non_live", lambda _root, owner: owner == PEER)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, PEER)])

    if route == "peer_split":
        split, unsettled = hp.peer_split(repo, ME, [PATH])
        assert {**split, **unsettled}[PATH]["owner"] == PEER
    else:
        assert [f.path for f in hp.unproduced_hunks(repo, ME, [PATH], own_plan=None)] == [PATH]
