"""land_run's landing set carries the run's refire own-delta union: a path only a prior attempt recorded lands, a peer's hunk stays out, a refused path is named and never committed whole."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import co_tenant_owner, land_run, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER = "ask-20261211T000001-cccccc"
MOD = "src/m.py"
TEST = "tests/test_m.py"
SHARED = "src/shared.py"
DECLARED = "src/a.py"


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())


def _blob(root, text: str) -> str:
    return write_object(resolve_git_common_dir(root), b"blob", text.encode("utf-8"))


def _kept(root, **paths: str) -> None:
    doc = {"chunks": {"C0": {"paths": {p: _blob(root, t) for p, t in paths.items()}}}}
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/kept.json", json.dumps(doc))


def _shared_text(edits: dict | None = None) -> str:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11))


def _land(root) -> dict:
    prod._author(root, DECLARED, "a = 1\n")
    prod._ask_script(root, DECLARED)
    prod._record_dir(root)
    return prod._land(root)


def test_a_zero_change_refire_lands_the_module_and_test_only_a_prior_attempt_recorded(repo) -> None:
    prod._write(repo, MOD, "VALUE = 7\n")
    prod._write(repo, TEST, "from src.m import VALUE\n\n\ndef test_value():\n    assert VALUE == 7\n")
    _kept(repo, **{MOD: "VALUE = 7\n", TEST: "from src.m import VALUE\n\n\ndef test_value():\n    assert VALUE == 7\n"})

    out = _land(repo)

    assert out["committed"] is True, out
    assert {MOD, TEST, DECLARED} <= set(prod._tree(repo))


def test_an_unrecorded_untracked_file_is_not_landed_with_the_union(repo) -> None:
    prod._write(repo, MOD, "VALUE = 7\n")
    prod._write(repo, "src/peer_untracked.py", "PEER = 1\n")
    _kept(repo, **{MOD: "VALUE = 7\n"})

    out = _land(repo)

    assert out["committed"] is True, out
    assert MOD in prod._tree(repo) and "src/peer_untracked.py" not in prod._tree(repo)


def test_a_peer_hunk_in_a_shared_path_never_reaches_the_landing_commit(repo, monkeypatch) -> None:
    prod._write(repo, SHARED, _shared_text())
    prod._git(["add", SHARED], repo)
    prod._git(["commit", "-q", "-m", "shared"], repo)
    prod._write(repo, SHARED, _shared_text({2: "PEER", 8: "OWN"}))
    own_edit_journal.append(record_dir(repo, RUN), SHARED, "edit", "line8", "OWN")
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )

    out = _land(repo)

    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{SHARED}"], repo) == _shared_text({8: "OWN"})


def test_a_union_refused_path_is_named_withheld_with_its_reason_and_never_committed_whole(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import refire_own_delta_union as rodu

    prod._write(repo, MOD, "VALUE = 7\n")
    _kept(repo, **{MOD: "VALUE = 7\n"})
    real = rodu.own_delta_union

    def refusing(root, run_id):
        got = real(root, run_id)
        entry = got.paths.pop(MOD)
        got.refused[MOD] = rodu.UnionEntry(MOD, None, entry.blob, entry.source, entry.run_id, "a peer hunk overlaps the run's")
        return got

    monkeypatch.setattr(rodu, "own_delta_union", refusing)

    out = _land(repo)

    assert MOD not in prod._tree(repo)
    assert out["withheld"][MOD] == f"{land_run.REFIRE_UNION_REFUSED}: a peer hunk overlaps the run's", out


def test_union_split_blobs_stages_the_image_only_for_a_path_whose_worktree_differs(repo) -> None:
    from coordinator_core.ops.dispatch_emit import refire_own_delta_union as rodu

    prod._write(repo, MOD, "VALUE = 7\n")
    prod._write(repo, TEST, "t = 1\n")
    union = rodu.Union()
    union.paths[MOD] = rodu.UnionEntry(MOD, b"VALUE = 7\n", None, rodu.SOURCE_KEPT, RUN)
    union.paths[TEST] = rodu.UnionEntry(TEST, b"t = 0\n", None, rodu.SOURCE_KEPT, RUN)

    got = land_run._union_split_blobs(repo, union, {MOD, TEST}, {})

    assert set(got) == {TEST}
    assert land_run._union_split_blobs(repo, union, {MOD, TEST}, {TEST: "x"}) == {}
