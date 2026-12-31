"""peer_split withholds a hunk only on positive other-writer evidence: an unattributed hunk on a path no
other writer touched is the run's own and lands whole (no split, no unsettled entry)."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import own_edit_journal, sibling_claims

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATH = "src/target.py"
ME = "ask-20261025T000000-aaaaaa"
PEER = "ask-20261024T000000-bbbbbb"
HEAD_LINES = [f"line{i}" for i in range(1, 41)]
THREE_PLACES = {3: "mine3", 20: "mine20", 38: "mine38"}


def _text(edits: dict, eol: str = "\n") -> bytes:
    return "".join(f"{edits.get(i, line)}{eol}" for i, line in enumerate(HEAD_LINES, 1)).encode()


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@pytest.fixture(params=["\n", "\r\n"], ids=["lf", "crlf"])
def repo(tmp_path, request):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "true" if request.param == "\r\n" else "false")
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text({}, request.param))
    _git(tmp_path, "add", PATH)
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / PATH).write_bytes(_text(THREE_PLACES, request.param))
    return tmp_path


@pytest.fixture
def evidence(monkeypatch):
    """No peer, no parked holder, no foreign dirt at baseline, no unlanded run; tests add what they need."""
    state: dict = {"unlanded": []}
    monkeypatch.setattr(hp, "_peer_owner", lambda *a: None)
    monkeypatch.setattr(hp, "_parked_holder", lambda *a: None)
    monkeypatch.setattr(hp, "_never_rewritten", lambda *a: False)
    monkeypatch.setattr(hp, "_baseline_names", lambda *a: True)
    monkeypatch.setattr(hp, "_predecessor_measured", lambda *a: False)
    monkeypatch.setattr(hp, "_is_run_own_artifact", lambda *a: False)
    monkeypatch.setattr(hp.RunInvariants, "manifest", lambda self: {})
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: list(state["unlanded"]))
    return state


def _unreadable_baseline(monkeypatch):
    def unreadable(root, run_id, path):
        raise ValueError("baseline delta is too coarse to attribute")

    monkeypatch.setattr(hp, "_unproduced", unreadable)


def _bad_hunks(monkeypatch):
    def produced(root, run_id, path):
        return "3, 20, 38", [], _git(root, "show", f"HEAD:{PATH}")

    monkeypatch.setattr(hp, "_unproduced", produced)


def _journal(root, run_id, old, new):
    own_edit_journal.append(root / "state" / "warp" / run_id, PATH, "edit", old, new)


def test_peerless_unjournaled_edit_lands_whole(repo, evidence, monkeypatch):
    _unreadable_baseline(monkeypatch)
    undetermined: list = []
    unattributable: dict = {}

    split, unsettled = hp.peer_split(repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable)

    assert (split, unsettled, undetermined, unattributable) == ({}, {}, [], {})


@pytest.mark.parametrize("arrange", [_unreadable_baseline, _bad_hunks])
def test_another_runs_recorded_hunk_still_splits_out(repo, evidence, monkeypatch, arrange):
    arrange(monkeypatch)
    evidence["unlanded"] = [PEER]
    _journal(repo, PEER, "line20\n", "mine20\n")
    _journal(repo, ME, "line3\n", "mine3\n")
    unattributable: dict = {}

    split, unsettled = hp.peer_split(repo, ME, [PATH], unattributable=unattributable, undetermined=[])

    assert unsettled == {}
    assert split[PATH]["owner"] == hp.UNKNOWN_OWNER and split[PATH]["lines"] == "20,1"
    assert unattributable == {PATH: "20,1"}
    blob = git_objects.read_object(resolve_git_common_dir(repo), split[PATH]["blob"])
    assert blob == ("blob", _text({3: "mine3", 38: "mine38"}))


def test_a_hunk_held_at_the_runs_baseline_still_splits_out(repo, evidence, monkeypatch):
    common = resolve_git_common_dir(repo)
    foreign = git_objects.write_object(common, b"blob", _text({20: "mine20"}))
    baseline = git_objects.write_object(common, b"blob", _text({20: "mine20", 38: "mine38"}))
    monkeypatch.setattr(hp.RunInvariants, "manifest", lambda self: {"foreign_at_baseline": {PATH: foreign}})
    monkeypatch.setattr(hp.RunInvariants, "baseline", lambda self: {PATH: baseline})
    undetermined: list = []

    split, unsettled = hp.peer_split(repo, ME, [PATH], unattributable={}, undetermined=undetermined)

    assert unsettled == {} and undetermined == []
    assert split[PATH]["owner"] == hp.UNKNOWN_OWNER
    assert split[PATH]["lines"] == "20,1"
    assert git_objects.read_object(common, split[PATH]["blob"]) == ("blob", _text({3: "mine3", 38: "mine38"}))


def test_unreadable_foreign_baseline_does_not_prove_a_peer_hunk(repo, evidence, monkeypatch):
    _bad_hunks(monkeypatch)
    monkeypatch.setattr(hp.RunInvariants, "manifest", lambda self: {"foreign_at_baseline": {PATH: "a" * 40}})
    undetermined: list = []

    assert hp.peer_split(repo, ME, [PATH], undetermined=undetermined) == ({}, {})
    assert undetermined == [PATH]


def test_unproduced_hunks_without_other_writer_evidence_stay_whole(repo, evidence, monkeypatch):
    _bad_hunks(monkeypatch)
    undetermined: list = []
    unattributable: dict = {}

    split, unsettled = hp.peer_split(repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable)

    assert (split, unsettled, undetermined, unattributable) == ({}, {}, [], {})


def test_foreign_at_baseline_is_other_writer_evidence(repo, evidence, monkeypatch):
    monkeypatch.setattr(hp.RunInvariants, "manifest", lambda self: {"foreign_at_baseline": {PATH: "a" * 40}})

    assert hp._other_writer(repo, ME, PATH) is True


@pytest.mark.parametrize("arrange", [_bad_hunks, _unreadable_baseline])
def test_unreadable_evidence_is_undetermined(repo, evidence, monkeypatch, arrange):
    arrange(monkeypatch)

    def boom(*a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", boom)

    undetermined: list = []
    unattributable: dict = {}
    with pytest.raises(OSError, match="unreadable"):
        hp._other_writer(repo, ME, PATH)
    assert hp.peer_split(repo, ME, [PATH], undetermined=undetermined, unattributable=unattributable) == ({}, {})
    assert undetermined == [PATH]
    assert unattributable == {PATH: "unreadable"}


def test_no_evidence_is_no_other_writer(repo, evidence):
    assert hp._other_writer(repo, ME, PATH) is False


def test_malformed_peer_journal_is_undetermined(repo, evidence, monkeypatch):
    _unreadable_baseline(monkeypatch)
    evidence["unlanded"] = [PEER]
    _journal(repo, PEER, "line20\n", "mine20\n")
    journal = own_edit_journal.journal_path(repo / "state" / "warp" / PEER)
    journal.write_bytes(b"{invalid\n")
    undetermined: list = []

    assert hp.peer_split(repo, ME, [PATH], undetermined=undetermined) == ({}, {})
    assert undetermined == [PATH]
