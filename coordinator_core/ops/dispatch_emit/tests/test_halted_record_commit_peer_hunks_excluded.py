"""The halt-records commit never stages a product path a peer run also edits (R4 cases 5-9, R6).

Two runs edit one product file: the halt commit lands none of it, so neither the halting run's hunk nor the live peer's hunk reaches HEAD and both stay in the worktree
uncommitted and the path is withheld as `halt-record-commit-refuses-product-path`. A path with no recorded own
hunk and an unowned hunk is withheld as unproduced. Case 9 (example-game-repo b9c1a5-1 swept run c35e97-2's live driver.py
hunks) is the same shape in a second repo."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import hunk_provenance, stranded_sibling, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PRODUCT_REASON
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    _landed,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SHARED = "src/shared.py"
PEER_RUN = "ask-20261114T205015-c35e97"


def _text(edits: dict) -> str:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11))


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _blob(root, text: str, path: str = SHARED) -> str:
    _write(root, path, text)
    return _git(["hash-object", "-w", path], root).strip()


def _scene(
    root, *, own_recorded: bool, peer_recorded: bool, path: str = SHARED, peer_run: str = PEER_RUN,
) -> None:
    """HEAD holds line1..10; the run baselined HEAD, owns line 8; the live peer run wrote line 2."""
    _write(root, path, _text({}))
    _git(["add", path], root)
    _git(["commit", "-q", "-m", "shared"], root)
    head_blob = _blob(root, _text({}), path)
    own_blob = _blob(root, _text({8: "OWN"}), path)
    peer_blob = _blob(root, _text({2: "PEER"}), path)
    _write(root, path, _text({2: "PEER", 8: "OWN"}))
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "ledger-check",
        "run_artifacts": {"withheld": {path: "halt-record-only"}},
    }))
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": {path: head_blob}}))
    if own_recorded:
        stranded_sibling.write(root / record, {path: {"base": head_blob, "run": own_blob}})
    if peer_recorded:
        stranded_sibling.write(root / RECORD_DIR_ROOT / peer_run, {path: {"base": head_blob, "run": peer_blob}})


def _land_only(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def test_the_halting_runs_hunk_lands_and_the_live_peers_hunk_stays_uncommitted(repo):
    _scene(repo, own_recorded=True, peer_recorded=True)

    out = _land_only(repo)

    assert out["withheld"][SHARED] == HALT_PRODUCT_REASON, out
    assert SHARED not in _landed(repo, out, "--name-only")
    assert _git(["show", f"HEAD:{SHARED}"], repo) == _text({})
    assert (repo / SHARED).read_text(encoding="utf-8") == _text({2: "PEER", 8: "OWN"})


def test_a_path_no_peer_run_records_is_still_product_and_stays_uncommitted(repo):
    _scene(repo, own_recorded=True, peer_recorded=False)

    out = _land_only(repo)

    assert out["withheld"][SHARED] == HALT_PRODUCT_REASON, out
    assert SHARED not in _landed(repo, out, "--name-only")
    assert _git(["show", f"HEAD:{SHARED}"], repo) == _text({})
    assert (repo / SHARED).read_text(encoding="utf-8") == _text({2: "PEER", 8: "OWN"})


def test_an_unowned_hunk_on_a_product_path_stays_uncommitted_with_the_runs_own_hunk(repo):
    _scene(repo, own_recorded=True, peer_recorded=False)
    baseline = _blob(repo, _text({2: "PEER"}))
    _write(repo, SHARED, _text({2: "PEER", 8: "OWN"}))
    manifest = repo / RECORD_DIR_ROOT / RUN / "manifest.json"
    manifest.write_text(json.dumps({"rows": [], "write_baseline": {SHARED: baseline}}), encoding="utf-8")

    out = _land_only(repo)

    assert out["withheld"][SHARED] == HALT_PRODUCT_REASON, out
    assert SHARED not in _landed(repo, out, "--name-only")
    assert _git(["show", f"HEAD:{SHARED}"], repo) == _text({})
    assert (repo / SHARED).read_text(encoding="utf-8") == _text({2: "PEER", 8: "OWN"})


def test_a_path_with_no_recorded_own_hunk_and_an_unowned_hunk_is_withheld(repo):
    _scene(repo, own_recorded=False, peer_recorded=False)
    manifest = repo / RECORD_DIR_ROOT / RUN / "manifest.json"
    manifest.write_text(
        json.dumps({"rows": [], "write_baseline": {SHARED: _blob(repo, _text({2: "PEER"}))}}), encoding="utf-8"
    )
    _write(repo, SHARED, _text({2: "PEER", 8: "OWN"}))

    out = _land_only(repo)

    assert out["withheld"][SHARED] == hunk_provenance.FOREIGN_HUNK_UNPRODUCED
    assert SHARED not in _landed(repo, out, "--name-only")


def test_case9_example_game_repo_b9c1a5_never_sweeps_live_run_c35e97s_driver_hunks_into_a_halt_commit(repo):
    driver, live_peer = "Source/Example-Game-Repo/driver.py", "ask-20261114T203000-c35e97"
    _scene(repo, own_recorded=True, peer_recorded=True, path=driver, peer_run=live_peer)

    out = _land_only(repo)

    assert out["withheld"][driver] == HALT_PRODUCT_REASON, out
    assert driver not in _landed(repo, out, "--name-only")
    assert _git(["show", f"HEAD:{driver}"], repo) == _text({})
    assert (repo / driver).read_text(encoding="utf-8") == _text({2: "PEER", 8: "OWN"})
