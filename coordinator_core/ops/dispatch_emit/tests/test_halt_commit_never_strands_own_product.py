"""A halt-record commit never carries the run's own product: each such path is withheld with a reason and stays dirty, a peer run live."""

from __future__ import annotations

import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, land_run_halt, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as land_fixtures
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import repo as land_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    OTHER,
    PASSING,
    RUN,
    _call,
    _git,
    _landed,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN = "docs/plans/p.md"
CREDITED = "pkg/a.py"  # chunk C1: reported DONE, so credited and landed
CODED = "pkg/hook.py"  # chunk C2: plan row coded, report PARTIAL, so not credited
PEER_DIRT = "pkg/peer.py"  # dirty before the stage marker, in no chunk: a peer's
HALT = {"halted": "commit", "reason": "peer-hunks-co-declared", HALT_PLAN_FIELD: PLAN}
SECOND = 10**9


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _plan(root) -> None:
    rows = "".join(
        f"- id: {rid}\n  title: t\n  change_kind: script-edit\n  surface: {path}\n  writes: [{path}]\n"
        + (f"  disposition: coded\n  disposition_ref: {'a' * 40}\n" if rid == "C2" else "  disposition: open\n")
        + "  body: |\n    Do it.\n"
        for rid, path in (("C1", CREDITED), ("C2", CODED))
    )
    _write(
        root, PLAN, f"---\ntitle: p\n---\n\n# p\n\n## Goal\n\ng\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"
    )
    _git(["add", PLAN], root)
    _git(["commit", "-q", "-m", "plan", "--", PLAN], root)


def _seed(root) -> None:
    for rel in (CREDITED, CODED, PEER_DIRT):
        _write(root, rel, "v = 0\n")
    _git(["add", "pkg"], root)
    _git(["commit", "-q", "-m", "seed pkg"], root)


def _peer_edit_before_stage(root) -> None:
    _write(root, PEER_DIRT, "v = 'peer edit before stage'\n")
    old = time.time_ns() - 100 * SECOND
    os.utime(root / PEER_DIRT, ns=(old, old))


def _own_edits(root) -> None:
    _write(root, CREDITED, "v = 100\n")
    _write(root, CODED, "v = 2000\n")


def _halt_commit_names(root, out) -> set:
    return set(_landed(root, {**out, "sha": out["halt_commit"]["sha"]}, "--name-only"))


def _assert_never_stranded(root, out, *, landed: set, withheld: dict, product_lands: bool = False) -> None:
    """The coded path is withheld with a reason and still dirty; the peer path is neither.

    ``product_lands`` is for the land_run halted mode only, whose separate verified-code commit lands product
    by design; the terminal_commit halt-record commit never carries it."""
    assert out["committed"] is False and out["halt_commit"]["committed"] is True, out
    assert CREDITED in out["missing_code_writes"], out
    named = {p for p, reason in withheld.items() if isinstance(reason, str) and reason.strip()}
    for own in (CREDITED, CODED):
        if product_lands:
            assert own in landed or own in named, (
                f"own path {own} edited by the run is neither in the halt commit {sorted(landed)} "
                f"nor in withheld {sorted(withheld)}"
            )
            continue
        assert own not in landed, f"product {own} rode the halt-record commit {sorted(landed)}"
        assert own in named, f"own path {own} is not withheld with a reason: {sorted(withheld)}"
        assert own in _git(["status", "--porcelain", "-uall"], root)
    assert PEER_DIRT not in landed and PEER_DIRT not in withheld
    assert PEER_DIRT in _git(["status", "--porcelain", "-uall"], root)


@pytest.fixture
def peer_live_run(repo, monkeypatch):
    """Tracked chunk paths edited after the stage marker, a peer run live, no touch record, no write_baseline."""
    _seed(repo)
    _plan(repo)
    _peer_edit_before_stage(repo)
    record = _write_record(repo, RUN)
    assert stage_dirt_snapshot.write_snapshot(repo, record) is not None
    _own_edits(repo)
    _marker_script(
        repo, [("C1", [CREDITED]), ("C2", [CODED])], {"C1": "DONE: C1\n", "C2": "PARTIAL: C2\n"}
    )
    monkeypatch.setattr(halted_record_commit, "_live_run_ids", lambda *_a, **_k: [RUN, OTHER])
    monkeypatch.setattr(halted_record_commit, "_run_written", lambda *_a, **_k: [])
    return repo


def test_a_coded_uncredited_own_path_is_withheld_not_landed_with_a_peer_live(peer_live_run):
    out = _call(peer_live_run, HALT, **PASSING)

    _assert_never_stranded(
        peer_live_run, out,
        landed=_halt_commit_names(peer_live_run, out),
        withheld=out["run_artifacts"]["withheld"],
    )


def test_a_peer_only_dirty_path_is_neither_landed_nor_withheld_as_own(peer_live_run):
    out = _call(peer_live_run, HALT, **PASSING)

    assert PEER_DIRT not in _halt_commit_names(peer_live_run, out)
    assert PEER_DIRT not in out["run_artifacts"]["withheld"]
    assert PEER_DIRT in _git(["status", "--porcelain", "-uall"], peer_live_run)


def test_the_land_run_halted_mode_never_strands_a_coded_uncredited_own_path(land_repo, monkeypatch):
    root = land_repo
    _seed(root)
    _plan(root)
    _peer_edit_before_stage(root)
    land_fixtures._record(root)
    _own_edits(root)
    land_fixtures._write(root, "reports/C1.md", "DONE: C1\n")
    land_fixtures._write(root, "reports/C2.md", "PARTIAL: C2\n")
    _marker_script(root, [("C1", [CREDITED]), ("C2", [CODED])])
    monkeypatch.setattr(land_run_halt, "_live_run_ids", lambda *_a, **_k: [land_fixtures.RUN, land_fixtures.PEER_RUN])
    monkeypatch.setattr(halted_record_commit, "_run_written", lambda *_a, **_k: [])

    out = land_fixtures._call(root, HALT, **PASSING)

    names = set(land_fixtures._names(root, out["halt_commit"]["sha"]))
    _assert_never_stranded(root, out, landed=names, withheld=out.get("withheld") or {}, product_lands=True)


def test_a_populated_run_written_still_withholds_the_coded_uncredited_path(peer_live_run, monkeypatch):
    monkeypatch.setattr(halted_record_commit, "_run_written", lambda *_a, **_k: [CREDITED])

    out = _call(peer_live_run, HALT, **PASSING)

    _assert_never_stranded(
        peer_live_run, out,
        landed=_halt_commit_names(peer_live_run, out),
        withheld=out["run_artifacts"]["withheld"],
    )
