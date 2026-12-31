"""A run's file whose journal misses an edit never lands whole: a matching write print or a review-judged sha
says what the bytes are, not who wrote each line. The file stays in the worktree and the reply names it."""

from __future__ import annotations

import hashlib
import json

import pytest

from coordinator_core.ops.dispatch_emit import (
    co_tenant_owner,
    land_run,
    own_delta_live,
    own_edit_journal,
    run_write_prints,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER = "ask-20261211T000001-cccccc"
MOD = "src/m.py"
DECLARED = "src/a.py"
SIDECAR = "reviewer-sidecar.md"
SEED = "".join(f"line{i}\n" for i in range(1, 11))
# line2 was edited by the run, then rewritten outside the edit tools, then line2 edited again by an edit tool.
TREE = SEED.replace("line2\n", "third\n").replace("line9\n", "shell9\n")


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())


def _peer_names_path(monkeypatch) -> None:
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (PEER,))


def _seed(root, tree: str = TREE, *, printed: bool = True) -> None:
    prod._write(root, MOD, SEED)
    prod._git(["add", MOD], root)
    prod._git(["commit", "-q", "-m", "mod"], root)
    head = prod._git(["rev-parse", "HEAD"], root).strip()
    rdir = record_dir(root, RUN)
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"run_base_sha": head}))
    own_edit_journal.append(rdir, MOD, "edit", "line2", "second")
    own_edit_journal.append(rdir, MOD, "edit", "never-journaled", "third")
    (root / MOD).write_bytes(tree.encode("utf-8"))
    if printed:
        run_write_prints.record(root, RUN, [MOD])


def _derive(root):
    return own_delta_live.derive_own_delta(root, RUN, [MOD])[MOD]


def _pin(root) -> dict:
    return {MOD: [hashlib.sha256((root / MOD).read_bytes().replace(b"\r\n", b"\n")).hexdigest()]}


def _land(root, **extra) -> dict:
    prod._author(root, DECLARED, "a = 1\n")
    prod._ask_script(root, DECLARED)
    prod._record_dir(root)
    return prod._land(root, **extra)


def _assert_left_and_named(root, out: dict) -> None:
    assert prod._git(["show", f"HEAD:{MOD}"], root) == SEED, out
    assert (root / MOD).read_text(encoding="utf-8") == TREE
    assert MOD in (out.get("withheld") or {}), out


def test_a_missed_edit_with_a_matching_write_print_stays_in_the_worktree(repo) -> None:  # noqa: F811
    _seed(repo)

    _assert_left_and_named(repo, _land(repo))


def test_a_missed_edit_with_a_matching_review_sha_stays_in_the_worktree(repo) -> None:  # noqa: F811
    _seed(repo, printed=False)
    pin = _pin(repo)[MOD][0]
    (repo / SIDECAR).write_text(
        f"---\nverdict: PASS\njudged_sha256:\n  {MOD}: '{pin}'\n---\n", encoding="utf-8", newline="\n"
    )

    out = _land(repo, inline_review={**prod.REVIEWED, "wave_sidecar_paths": [SIDECAR]})

    _assert_left_and_named(repo, out)


def test_a_file_another_run_also_wrote_keeps_the_replay_refusal(repo, monkeypatch) -> None:  # noqa: F811
    _seed(repo)
    own_edit_journal.append(record_dir(repo, PEER), MOD, "edit", "gone", "also-gone")
    _peer_names_path(monkeypatch)

    out = _land(repo)

    assert prod._git(["show", f"HEAD:{MOD}"], repo) == SEED
    assert out["withheld"][MOD] == f"{land_run.REFIRE_UNION_REFUSED}: {own_delta_live._NO_REPLAY}", out


def test_a_replayable_journal_keeps_its_image(repo) -> None:  # noqa: F811
    # the unjournaled line9 change tells a replayed image apart from the whole tree.
    _seed(repo, tree=SEED.replace("line2\n", "second\n").replace("line9\n", "shell9\n"))
    own_edit_journal.journal_path(record_dir(repo, RUN)).unlink()
    own_edit_journal.append(record_dir(repo, RUN), MOD, "edit", "line2", "second")

    assert _derive(repo).image == SEED.replace("line2\n", "second\n").encode("utf-8")
