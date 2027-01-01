"""Two runs edit one file and the peer halts: the landing run takes only its own lines, whether the peer's hold
stands or is dropped."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_hold_release, own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit import halted_phantom_release, land_run, live_run_index, peer_hunk_gate
from coordinator_core.ops.dispatch_emit import release_halted_path, restore_evicted_op
from coordinator_core.ops.dispatch_emit import run_token, run_write_prints, sibling_claims
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_undeclared_and_created_files_land_only_with_proof import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OTHER = "pkg/other.py"
OWNER_SESSION = "11111111-aaaa-bbbb-cccc-222222222222"


def _run_id(age: int, tail: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age))}-{tail}"


OLD = _run_id(halted_hold_release.STALE_HOLD_BOUND_SECONDS + 3600, "bbbbbb")
FRESH = _run_id(60, "cccccc")
PEER = OLD


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, 201)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return "\n".join(rows) + "\n"


OWN_ONLY = _body(l50="x_50 = 'OWN'")
PEER_ONLY = _body(l110="x_110 = 'PEER'")
BOTH = _body(l50="x_50 = 'OWN'", l110="x_110 = 'PEER'")


def _commit(root: Path, files: dict) -> str:
    for rel, text in files.items():
        prod._write(root, rel, text)
    prod._git(["add", *files], root)
    prod._git(["commit", "-q", "-m", "c"], root)
    return prod._git(["rev-parse", "HEAD"], root).strip()


def _rdir(root: Path, run_id: str) -> Path:
    path = root / RECORD_DIR_ROOT / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _print(root: Path, run_id: str, text: str, *, since: float | None = None) -> None:
    """The real write records: `run_id` wrote X as `text`, in its edit journal and its print ledger."""
    journaled_write(root, run_id, X, text)
    _rdir(root, run_id)
    run_write_prints.record(root, run_id, [X], window_start=since)


def _halt(root: Path, *, sha: str | None = None, base: str | None = None, withheld: bool = True,
          status: str = "halted") -> None:
    rdir = _rdir(root, PEER)
    body: dict = {"status": status, "run_id": PEER, "run_artifacts": {"withheld": {X: "peer-held"} if withheld else {}}}
    if sha:
        body["sha"] = sha
    if base:
        body["run_base_sha"] = base
    (rdir / "halted.json").write_text(json.dumps(body), encoding="utf-8")
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [X]}]}), encoding="utf-8")


def _two_runs(root: Path) -> None:
    """The peer writes its line first; the landing run then writes its own into the same file."""
    _print(root, PEER, PEER_ONLY, since=time.time())
    time.sleep(0.02)
    _print(root, prod.RUN, BOTH, since=time.time())


def _blob(root: Path, text: str) -> str:
    prod._write(root, "peer.tmp", text)
    sha = prod._git(["hash-object", "-w", "--", "peer.tmp"], root).strip()
    (root / "peer.tmp").unlink()
    return sha


def _candidate(root: Path, tree: str = BOTH) -> bytes:
    head = prod._git(["show", f"HEAD:{X}"], root).encode()
    return ohc.candidate(root, prod.RUN, X, head, tree.encode(), declared=True).get("bytes", head)


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    """These tests judge whose lines land, not the verdict or the test gate."""
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})


@pytest.fixture
def seeded(repo):  # noqa: F811
    _commit(repo, {X: _body()})
    return repo


def test_a_path_withheld_at_the_halt_stays_the_peers_though_the_halt_commit_touched_it(seeded):
    base = prod._git(["rev-parse", "HEAD"], seeded).strip()
    sha = _commit(seeded, {X: _body(l1="x_1 = 'PARTIAL'")})
    _print(seeded, PEER, _body(l1="x_1 = 'PARTIAL'", l110="x_110 = 'PEER'"), since=time.time())
    time.sleep(0.02)
    _print(seeded, prod.RUN, _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'", l110="x_110 = 'PEER'"), since=time.time())
    _halt(seeded, sha=sha, base=base)

    out = _candidate(seeded, _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'", l110="x_110 = 'PEER'"))

    assert out == _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'").encode()


def test_another_runs_commit_inside_the_halt_range_does_not_land_the_peer(seeded):
    base = prod._git(["rev-parse", "HEAD"], seeded).strip()
    _commit(seeded, {X: _body(l1="x_1 = 'THIRD'")})
    sha = _commit(seeded, {OTHER: "halt = 1\n"})
    third = "x_1 = 'THIRD'"
    _print(seeded, PEER, _body(l1=third, l110="x_110 = 'PEER'"), since=time.time())
    time.sleep(0.02)
    both = _body(l1=third, l50="x_50 = 'OWN'", l110="x_110 = 'PEER'")
    _print(seeded, prod.RUN, both, since=time.time())
    _halt(seeded, sha=sha, base=base, withheld=False)

    assert _candidate(seeded, both) == _body(l1=third, l50="x_50 = 'OWN'").encode()


def test_a_resumed_peer_is_still_writing_though_its_old_halt_commit_touched_the_path(seeded):
    base = prod._git(["rev-parse", "HEAD"], seeded).strip()
    sha = _commit(seeded, {X: _body(l1="x_1 = 'PARTIAL'")})
    peer = _body(l1="x_1 = 'PARTIAL'", l110="x_110 = 'PEER'")
    both = _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'", l110="x_110 = 'PEER'")
    _print(seeded, PEER, peer, since=time.time())
    time.sleep(0.02)
    _print(seeded, prod.RUN, both, since=time.time())
    _halt(seeded, sha=sha, base=base, withheld=False, status="resumed")

    assert PEER in ohc._peer_dirs(seeded, prod.RUN, X)
    assert _candidate(seeded, both) == _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'").encode()


def test_a_halt_commit_that_took_part_of_the_file_leaves_the_peer_an_owner(seeded):
    sha = _commit(seeded, {X: _body(l1="x_1 = 'PARTIAL'")})
    peer = _body(l1="x_1 = 'PARTIAL'", l110="x_110 = 'PEER'")
    both = _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'", l110="x_110 = 'PEER'")
    _print(seeded, PEER, peer, since=time.time())
    time.sleep(0.02)
    _print(seeded, prod.RUN, both, since=time.time())
    _halt(seeded, sha=sha, withheld=False)

    assert PEER in ohc._peer_dirs(seeded, prod.RUN, X)
    assert _candidate(seeded, both) == _body(l1="x_1 = 'PARTIAL'", l50="x_50 = 'OWN'").encode()


def test_a_peer_with_a_kept_blob_and_no_print_ledger_keeps_its_line(seeded):
    """The run's earlier print holds the peer's line only because a print is the whole file."""
    _print(seeded, prod.RUN, BOTH, since=time.time())
    _print(seeded, prod.RUN, OWN_ONLY, since=time.time())
    sha = _blob(seeded, PEER_ONLY)
    (_rdir(seeded, PEER) / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {X: sha}}}}), encoding="utf-8")
    _halt(seeded)

    assert _candidate(seeded) == OWN_ONLY.encode()


def _holder(root: Path, monkeypatch, *, live: bool, peer: str) -> None:
    """A halted peer withholding X, its emitting session `live`."""
    monkeypatch.setitem(globals(), "PEER", peer)
    _two_runs(root)
    _halt(root)
    script = root / RUN_DIR_ROOT / f"{PEER}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"session_id": OWNER_SESSION}), encoding="utf-8")
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda _sid, *a, **k: live)


def _holders(root: Path) -> list:
    return [s for _p, s in peer_hunk_gate.co_declared_peer_holds(root, prod.RUN, [X], [X])]


def _land(root: Path) -> tuple:
    prod._author(root, X, (root / X).read_text(encoding="utf-8"))
    # trap: without its stage manifest a landing takes whole files, so it refuses one that holds a peer's line.
    _stage(root, X)
    prod._record_dir(root)
    out = prod._land(root)
    return prod._git(["show", f"HEAD:{X}"], root), out


@pytest.fixture
def only_the_dead_owner_arm(monkeypatch):
    """The dead owner that the phantom release did not take."""
    monkeypatch.setattr(halted_phantom_release, "phantom_holders", lambda *a, **k: set())


def test_a_dead_owner_with_its_lines_still_in_the_tree_keeps_its_hold(seeded, monkeypatch, only_the_dead_owner_arm):
    _holder(seeded, monkeypatch, live=False, peer=FRESH)

    assert _holders(seeded) == [FRESH]
    assert _candidate(seeded) == OWN_ONLY.encode()
    landed, out = _land(seeded)
    assert "PEER" not in landed, out
    assert (seeded / X).read_text(encoding="utf-8") == BOTH


def test_a_dead_owners_later_unrecorded_edit_keeps_its_hold(seeded, monkeypatch, only_the_dead_owner_arm):
    _holder(seeded, monkeypatch, live=False, peer=FRESH)
    prod._write(seeded, X, _body(l50="x_50 = 'OWN'", l150="x_150 = 'PEER, later shell edit'"))

    assert _holders(seeded) == [FRESH]
    landed, out = _land(seeded)
    assert "PEER" not in landed, out


def test_a_missing_live_run_index_still_names_the_live_run(seeded):
    """The token records answer for the index."""
    run_token.mint(seeded, FRESH, "peer.mjs", session_id=OWNER_SESSION)
    live_run_index.index_path(seeded).unlink()

    assert FRESH in sibling_claims.live_unlanded_candidates(seeded)


def test_no_live_run_index_and_unreadable_tokens_hold_the_path(seeded, monkeypatch):
    """Neither source answers: the sibling set is unknown."""
    _two_runs(seeded)
    run_token.mint(seeded, FRESH, "peer.mjs", session_id=OWNER_SESSION)
    live_run_index.index_path(seeded).unlink()

    def unreadable(*_a, **_k):
        raise OSError("incomplete token scan")

    monkeypatch.setattr(run_token, "held_records", unreadable)

    assert _holders(seeded) == [sibling_claims.LIVE_INDEX_UNAVAILABLE]


def test_a_live_owners_hold_keeps_its_line_out_of_the_commit(seeded, monkeypatch):
    _holder(seeded, monkeypatch, live=True, peer=FRESH)

    assert _holders(seeded) == [FRESH]
    landed, out = _land(seeded)
    assert "PEER" not in landed, out


@pytest.mark.parametrize(("live", "peer"), [(True, "OLD"), (False, "FRESH")], ids=["old-run-id", "phantom"])
def test_a_hold_released_upstream_still_lands_only_the_landing_runs_lines(seeded, monkeypatch, live, peer):
    _holder(seeded, monkeypatch, live=live, peer={"OLD": OLD, "FRESH": FRESH}[peer])

    assert _candidate(seeded) == OWN_ONLY.encode()
    landed, out = _land(seeded)
    assert landed == OWN_ONLY, out
    assert (seeded / X).read_text(encoding="utf-8") == BOTH
    assert out["withheld"] == {X: f"withheld by {PEER}"}, out


def test_a_line_the_peer_released_lands_once_the_run_accepts_it(seeded, monkeypatch):
    """The release ends the hold; the line becomes the run's own with the acceptance the landing prints."""
    _holder(seeded, monkeypatch, live=False, peer=FRESH)
    (_rdir(seeded, PEER) / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: _blob(seeded, PEER_ONLY)}}}}), encoding="utf-8")
    freed = release_halted_path._handler(
        {"run_id": PEER, "path": X, "reason": "adopted by the landing run"}, repo_root=seeded)
    assert freed["released"] is True, freed

    landed, out = _land(seeded)
    assert landed == OWN_ONLY, out
    assert (seeded / X).read_text(encoding="utf-8") == BOTH

    call = json.loads(re.search(r"dispatch\.restore_evicted '(\{.*?\})'", out["unlanded_lines"]).group(1))
    assert "refused" not in restore_evicted_op._handler(call, repo_root=seeded)
    again = prod._land(seeded)
    assert prod._git(["show", f"HEAD:{X}"], seeded) == BOTH, again


def test_a_landing_beside_no_halted_run_takes_the_whole_file(seeded):
    _print(seeded, prod.RUN, OWN_ONLY, since=time.time())

    landed, out = _land(seeded)
    assert landed == OWN_ONLY and X not in (out.get("withheld") or {}), out
