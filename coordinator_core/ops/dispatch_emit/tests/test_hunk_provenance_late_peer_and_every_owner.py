"""A peer's recorded edit made after this run staged stays the peer's, and every recorded owner and the
halted holder is asked, not the first alone."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, peer_hunk_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PATH = "src/long.py"
OTHER = "src/other.py"
ME = "ask-20261222T000000-aaaaaa"
PEER = "ask-20261221T000000-bbbbbb"
FIRST = "ask-20261220T000000-cccccc"


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 830)).encode()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags())


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "src").mkdir()
    for rel in (PATH, OTHER):
        (tmp_path / rel).write_bytes(_text())
        _git(tmp_path, "add", rel)
    _git(tmp_path, "commit", "-q", "-m", "c")
    return tmp_path


def _store(root: Path, data: bytes) -> str:
    return git_objects.write_object(git_dir.resolve_git_common_dir(root), b"blob", data)


def _write(root: Path, run: str, name: str, doc: object) -> None:
    rdir = root / "state" / "warp" / run
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / name).write_text(json.dumps(doc), encoding="utf-8")


def _stage(root: Path, tree: dict, paths: tuple = (PATH,)) -> None:
    sha = _store(root, _text())
    _write(root, ME, "manifest.json", {
        "rows": [{"id": "C1", "writes": list(paths)}], "write_baseline": {p: sha for p in paths},
    })
    _write(root, ME, "stage-dirt.json", {"schema": 3, "marker_ns": 1, "pre_stage": {}})
    for rel in paths:
        (root / rel).write_bytes(_text(tree))


def _journal(root: Path, run: str, *edits: dict, path: str = PATH) -> None:
    for edit in edits:
        for number, new in edit.items():
            own_edit_journal.append(root / "state" / "warp" / run, path, "edit", f"line{number}\n", f"{new}\n")


def _print(root: Path, run: str, tree: dict) -> None:
    _write(root, run, "write_prints.json", {PATH: _store(root, _text(tree))})


def _halted(root: Path, run: str, kept: dict | None = None) -> None:
    _write(root, run, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})
    _write(root, run, "halted.json", {
        "status": "halted", "run_id": run, "run_artifacts": {"withheld": {PATH: "halt-record-only"}},
    })
    if kept is not None:
        _write(root, run, "kept.json", {"chunks": {"C1": {"paths": {PATH: _store(root, _text(kept))}}}, "plan_gate": None})


def _landing(root: Path) -> tuple:
    settled: dict = {}
    found = hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=[], settled=settled)
    return found, settled


def _blob(root: Path, sha: str) -> bytes:
    return git_objects.read_object(git_dir.resolve_git_common_dir(root), sha)[1]


OWN = {326: "own"}
LATE = {300: "peer"}
BOTH = {**OWN, **LATE}


@pytest.mark.parametrize("record", ["journal", "print"])
def test_a_late_peer_edit_a_peer_records_is_the_peers(repo, record):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _print(repo, ME, OWN)
    _journal(repo, PEER, LATE) if record == "journal" else _print(repo, PEER, BOTH)

    split, unsettled = hp.peer_split(repo, ME, [PATH])
    found, settled = _landing(repo)

    assert unsettled == {} and found == []
    assert split[PATH]["lines"] == "300,1" and settled[PATH]["lines"] == "300"
    for entry in (split[PATH], settled[PATH]):
        assert entry["owner"] == PEER
        assert _blob(repo, entry["blob"]) == _text(OWN)


def _recent_run(tail: str) -> str:
    """A run id inside the run-token TTL: the halted-record scan reads no older one."""
    return f"ask-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{tail}"


def _halted_record(root: Path, run: str, record: str) -> None:
    """A real halted run withholding `PATH`, holding its late edit in `record` alone and no live token."""
    _halted(root, run, kept=LATE if record == "kept" else None)
    if record == "withheld":
        _write(root, run, "withheld-prints.json", {PATH: _store(root, _text(LATE))})
    if record == "own-delta":
        _write(root, run, "withheld-own-delta.json", {"paths": {PATH: {"blob": _store(root, _text(LATE))}}})


@pytest.mark.parametrize("holders", ["one", "second-of-two"])
@pytest.mark.parametrize("record", ["kept", "withheld", "own-delta"])
def test_a_late_edit_only_a_halted_holders_halt_record_carries_is_its(repo, record, holders):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _print(repo, ME, OWN)
    if holders == "second-of-two":
        _halted(repo, _recent_run("000000"), kept={600: "gone"})
    peer = _recent_run("ffffff")
    _halted_record(repo, peer, record)

    split, unsettled = hp.peer_split(repo, ME, [PATH])
    found, settled = _landing(repo)

    assert unsettled == {} and found == []
    assert split[PATH]["lines"] == "300,1" and settled[PATH]["lines"] == "300"
    for entry in (split[PATH], settled[PATH]):
        assert entry["owner"] == peer
        assert _blob(repo, entry["blob"]) == _text(OWN)


def test_a_halted_record_holding_a_hunk_this_run_journaled_takes_nothing(repo):
    _stage(repo, OWN)
    _journal(repo, ME, OWN)
    _halted(repo, _recent_run("ffffff"), kept=OWN)

    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})
    assert _landing(repo) == ([], {})


def test_a_peer_journal_beats_this_runs_print_at_the_landing_check(repo):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _print(repo, ME, BOTH)
    _journal(repo, PEER, LATE)

    found, settled = _landing(repo)

    assert found == []
    assert settled[PATH]["owner"] == PEER and settled[PATH]["lines"] == "300"
    assert _blob(repo, settled[PATH]["blob"]) == _text(OWN)


def test_a_peer_edit_inside_this_runs_later_whole_write_is_the_peers(repo):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    own_edit_journal.append(repo / "state" / "warp" / ME, PATH, "write", "", _text(BOTH).decode())
    _journal(repo, PEER, LATE)

    split, _ = hp.peer_split(repo, ME, [PATH])

    assert split[PATH]["owner"] == PEER and split[PATH]["lines"] == "300,1"
    assert _blob(repo, split[PATH]["blob"]) == _text(OWN)


def test_a_halted_holder_with_only_a_withheld_record_shows_its_hunk(repo):
    _stage(repo, BOTH)
    peer = _recent_run("ffffff")
    _halted_record(repo, peer, "withheld")

    assert hp._shows_hunk(repo, peer, PATH)


def test_a_peers_registry_hunk_is_foreign_on_an_unbaselined_surface(repo):
    hunk = ("insert", 0, 0, 0, 1)

    got = hp._registry_unbaselined(repo, ME, PATH, [], [b"row\n"], [hunk], None, {hunk})

    assert got == ("1", [], None)


@pytest.mark.parametrize("unreadable", ["halted records", "records of", "peer records"])
def test_an_unreadable_peer_record_is_said_and_names_no_peer(repo, monkeypatch, capsys, unreadable):
    from coordinator_core.ops.dispatch_emit import sibling_claims

    def fail(*args, **kwargs):
        raise OSError("unreadable")

    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _journal(repo, PEER, LATE)
    if unreadable == "halted records":
        monkeypatch.setattr(sibling_claims, "halted_records", fail)
        monkeypatch.setattr(hp, "_peer_record_runs", lambda *a: iter(()))
    elif unreadable == "records of":
        monkeypatch.setattr(hp, "_peer_blocks", fail)
    else:
        monkeypatch.setattr(hp, "_write_record_index", fail)
    head = _text().splitlines(keepends=True)
    committed = _text(BOTH).splitlines(keepends=True)
    common = git_dir.resolve_git_common_dir(repo)

    got = hp._peer_recorded_hunks(repo, common, ME, PATH, head, committed, hp._hunk_ops(head, committed), False)

    assert got == set()
    assert f"[own-hunks] advisory: {unreadable}" in capsys.readouterr().err


def test_a_late_edit_with_no_record_lands_with_this_run(repo):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)

    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})
    assert _landing(repo) == ([], {})


def test_a_hunk_both_runs_journaled_stays_this_runs(repo):
    _stage(repo, OWN)
    _journal(repo, ME, OWN)
    _journal(repo, PEER, OWN)

    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})
    assert _landing(repo) == ([], {})


def test_a_peer_print_holding_this_runs_journaled_hunk_takes_only_its_own(repo):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _print(repo, PEER, BOTH)

    split, _ = hp.peer_split(repo, ME, [PATH])

    assert split[PATH]["lines"] == "300,1"


def test_a_hunk_only_whole_images_carry_on_both_sides_stays_this_runs(repo):
    _stage(repo, BOTH)
    _print(repo, ME, BOTH)
    _print(repo, PEER, BOTH)

    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})


def _owners_are(monkeypatch, owners: list, halted: str | None) -> None:
    monkeypatch.setattr(hp, "_co_owner_live", lambda *a: True)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, o) for o in owners])
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **k: {PATH: halted} if halted else {})


def test_an_ended_first_owner_does_not_hide_a_live_second_one(repo, monkeypatch):
    _stage(repo, BOTH)
    _journal(repo, ME, OWN)
    _halted(repo, FIRST)
    _journal(repo, FIRST, {600: "gone"})
    _journal(repo, PEER, LATE)
    _owners_are(monkeypatch, [FIRST, PEER], None)

    assert hp._peer_owner(repo, ME, None, PATH) == PEER
    assert hp.peer_split(repo, ME, [PATH])[0][PATH]["owner"] == PEER


def test_an_ended_first_owner_does_not_hide_a_halted_holder(repo, monkeypatch):
    _stage(repo, BOTH)
    _halted(repo, FIRST)
    _journal(repo, FIRST, {600: "gone"})
    _halted(repo, PEER, kept=LATE)
    _owners_are(monkeypatch, [FIRST], PEER)

    assert hp._peer_owner(repo, ME, None, PATH) == PEER


def test_a_halted_holders_kept_hunk_on_an_owned_whole_file_is_not_credited(repo, monkeypatch):
    """Own edits far apart make the delta too coarse, so only the claim keeps the holder's hunk out."""
    mine = {100: "own100", 600: "own600"}
    tree = {**mine, 300: "peer"}
    _stage(repo, tree)
    _journal(repo, ME, mine)
    _print(repo, ME, tree)
    _halted(repo, PEER, kept=LATE)
    _write(repo, FIRST, "manifest.json", {"rows": [{"id": "C1", "writes": [PATH]}]})
    _owners_are(monkeypatch, [FIRST], PEER)
    assert hp.owned_whole(repo, ME, PATH)

    split, unsettled = hp.peer_split(repo, ME, [PATH])

    assert unsettled == {}
    assert split[PATH]["owner"] == PEER and split[PATH]["lines"] == "300,1"
    assert _blob(repo, split[PATH]["blob"]) == _text(mine)


def test_owners_all_ended_with_their_hunks_gone_credit_this_run(repo, monkeypatch):
    _stage(repo, OWN)
    _print(repo, ME, OWN)
    for run in (FIRST, PEER):
        _halted(repo, run, kept=LATE)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, FIRST), (PATH, PEER)])

    assert hp.peer_split(repo, ME, [PATH]) == ({}, {})
    assert _landing(repo) == ([], {})


@pytest.mark.parametrize("call", ["unproduced_hunks", "peer_split"])
def test_the_record_index_is_built_once_over_several_paths(repo, monkeypatch, call):
    _stage(repo, BOTH, paths=(PATH, OTHER))
    for path in (PATH, OTHER):
        _journal(repo, PEER, LATE, path=path)
    builds: list = []
    real = hp._write_record_index
    monkeypatch.setattr(hp, "_write_record_index", lambda root: builds.append(1) or real(root))

    getattr(hp, call)(repo, ME, [PATH, OTHER], own_plan=None)

    assert len(builds) == 1


def test_the_record_index_is_not_read_when_own_proof_settles_every_hunk(repo, monkeypatch):
    _stage(repo, OWN)
    _journal(repo, ME, OWN)
    monkeypatch.setattr(hp, "_write_record_index", lambda root: pytest.fail("index read"))

    assert _landing(repo) == ([], {})
