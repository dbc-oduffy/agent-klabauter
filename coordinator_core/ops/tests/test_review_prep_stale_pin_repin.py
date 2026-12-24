"""review.prep re-derives a run's pins from its measured delta: a measured path is re-pinned, a pinned
path the run never measured whose bytes moved is re-pinned and named, an own-delta path carrying
inseparable foreign hunks is refused by name, an absent record leaves pins alone."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import land_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-repin"
RUN = "warp-2026-12-09-stale-pin-fixture-aaaaaa-20261209T100000-bbbbbb"
OWN = "pkg/own.py"
MEASURED_ONLY = "pkg/measured_only.py"
FOREIGN = "pkg/foreign.py"
PLAN = "docs/plans/p.md"


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write_measured(repo: Path, paths) -> None:
    (record_dir(repo, RUN) / "measured-touched.json").write_text(json.dumps(sorted(paths)), encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    files = {rel: "v = 1\n" for rel in (OWN, MEASURED_ONLY, FOREIGN)}
    files[PLAN] = "---\nplan_id: pln-test-1\n---\n\n# p\n"
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    declared = [OWN, FOREIGN]
    (record / "manifest.json").write_text(
        json.dumps({"review_declared_paths": declared, "rows": [{"writes": declared}]}), encoding="utf-8"
    )

    def lookup(paths, **kw):
        found = _Found({p: [SESSION] for p in paths})
        found.recorded_kind = {p: {SESSION: "write"} for p in paths}
        return found

    monkeypatch.setattr(claim_index, "lookup", lookup)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "held_records", lambda root: [{"run_id": RUN, "session_id": SESSION, "minted_at": 0.0}])
    monkeypatch.setattr(wrd, "_live_peer_run", lambda *a, **kw: True)
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **kw: {})
    (tmp_path / OWN).write_text("v = 2\n" * 30, encoding="utf-8")
    (tmp_path / MEASURED_ONLY).write_text("v = 2\n" * 30, encoding="utf-8")
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {"run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )


def _sliced(reply: dict) -> set:
    return {f for s in reply.get("slices") or [] for f in s.get("files") or []}


def test_a_measured_path_missing_from_the_pin_list_is_re_pinned(repo):
    _write_measured(repo, [OWN, MEASURED_ONLY])
    reply = _prep(repo)
    assert reply["error"] is None
    assert MEASURED_ONLY in reply["reviewed_sha256"]
    assert {OWN, MEASURED_ONLY} <= _sliced(reply)


def test_a_pinned_path_outside_the_measured_delta_with_moved_bytes_is_re_pinned_not_refused(repo):
    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_text("v = 99\n" * 10, encoding="utf-8")
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["repinned_peer_drift"] == [FOREIGN]


def _journal_write(repo: Path, rel: str) -> None:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    own_edit_journal.append(record_dir(repo, RUN), rel, "write", "", "v = 2\n" * 30, run_id=RUN)


def _own_path_held_by_peer(monkeypatch, outcome, repo=None):
    if repo is not None:
        _journal_write(repo, OWN)
    monkeypatch.setattr(
        rp, "declared_paths_and_held", lambda *a, **kw: ([OWN, FOREIGN], {OWN: ["sess-other"]})
    )
    monkeypatch.setattr(
        rp, "_own_hunk_views", lambda *a, **kw: {OWN: rp._PathView(None, False, False, ((outcome, "peer-run"),))}
    )


def test_an_own_delta_path_carrying_inseparable_foreign_drift_is_still_refused_by_name(repo, monkeypatch):
    _write_measured(repo, [OWN])
    _own_path_held_by_peer(monkeypatch, "refused", repo)
    reply = _prep(repo)
    assert reply["error"].startswith("review.prep refused: stale-pin:")
    assert f"{OWN} (held by sess-other)" in reply["error"]
    assert FOREIGN not in reply["error"]


def test_an_own_delta_path_whose_foreign_hunks_separate_cleanly_is_not_refused(repo, monkeypatch):
    _write_measured(repo, [OWN])
    _own_path_held_by_peer(monkeypatch, "narrowed")
    assert _prep(repo)["error"] is None


def _refusing_views(monkeypatch):
    monkeypatch.setattr(
        rp, "_own_hunk_views", lambda root, run, paths: {p: rp._PathView(None, False, False, (("refused", "peer"),)) for p in paths}
    )


def _stale(repo: Path, paths):
    base = _git(repo, "rev-parse", "HEAD").strip()
    return rp.stale_pins(repo, RUN, base, paths, SESSION, {p: ["sess-other"] for p in paths})[0]


def test_a_withheld_peer_held_path_never_stale_pins(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_withhold

    _write_measured(repo, [OWN, FOREIGN])
    _journal_write(repo, FOREIGN)
    _refusing_views(monkeypatch)
    assert _stale(repo, [FOREIGN]) == [f"{FOREIGN} (held by sess-other)"]
    run_withhold.record(record_dir(repo, RUN), [{"path": FOREIGN, "reason": "peer file"}], "t")
    assert _stale(repo, [FOREIGN]) == []


def test_a_never_written_peer_held_path_never_stale_pins_but_a_written_one_does(repo, monkeypatch):
    _write_measured(repo, [OWN, FOREIGN])
    _refusing_views(monkeypatch)
    (repo / FOREIGN).write_text("v = 99\n" * 10, encoding="utf-8")
    assert _stale(repo, [OWN, FOREIGN]) == []
    _journal_write(repo, OWN)
    assert _stale(repo, [OWN, FOREIGN]) == [f"{OWN} (held by sess-other)"]


def test_a_pinned_path_outside_the_measured_delta_with_base_bytes_is_not_refused(repo):
    _write_measured(repo, [OWN])
    reply = _prep(repo)
    assert reply["error"] is None
    assert FOREIGN not in reply["reviewed_sha256"]


def test_a_crlf_only_difference_is_not_a_moved_pin(repo):
    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_bytes(b"v = 1\r\n")
    assert _prep(repo)["error"] is None


def test_an_absent_measured_record_leaves_the_pins_and_says_so(repo):
    (repo / FOREIGN).write_text("v = 99\n" * 10, encoding="utf-8")
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["pin_reconcile"] == "no-measured-delta"


def test_a_measured_overflow_refuses_naming_the_paths(repo):
    extra = [f"pkg/extra_{i}.py" for i in range(rp.MAX_ADOPTED_UNDECLARED + 1)]
    for rel in extra:
        (repo / rel).write_text("x = 1\n", encoding="utf-8")
    _write_measured(repo, [OWN, *extra])
    reply = _prep(repo)
    assert reply["error"].startswith("review.prep refused: measured-overflow:")
    assert extra[0] in reply["error"] and extra[-1] in reply["error"]


def test_stale_pins_names_the_holder_of_a_re_pinned_path_and_spawns_nothing(repo, monkeypatch):
    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_text("v = 99\n", encoding="utf-8")
    monkeypatch.setattr(rp, "run_git", lambda *a, **kw: pytest.fail("a git spawn per path"))
    base = _git(repo, "rev-parse", "HEAD").strip()
    stale, repinned, status = rp.stale_pins(repo, RUN, base, [OWN, FOREIGN], SESSION, {FOREIGN: ["sess-other"]})
    assert status == "reconciled"
    assert stale == []
    assert repinned == [f"{FOREIGN} (held by sess-other)"]


def test_an_unreadable_stage_snapshot_narrows_the_delta_and_says_so(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    _write_measured(repo, [OWN])
    monkeypatch.setattr(stage_dirt_snapshot, "read_snapshot", lambda record: (_ for _ in ()).throw(ValueError("bad")))
    base = _git(repo, "rev-parse", "HEAD").strip()
    assert rp.stale_pins(repo, RUN, base, [OWN, FOREIGN], SESSION) == ([], [], "measured-delta-only")
    (repo / FOREIGN).write_text("v = 99\n", encoding="utf-8")
    assert rp.stale_pins(repo, RUN, base, [OWN, FOREIGN], SESSION) == ([], [FOREIGN], "measured-delta-only")


def test_a_peer_held_measured_path_is_not_re_pinned(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_set

    _write_measured(repo, [OWN, MEASURED_ONLY])
    monkeypatch.setattr(
        run_write_set, "_without_peer_held", lambda root, paths, sid, rid: [p for p in paths if p != MEASURED_ONLY]
    )
    reply = _prep(repo)
    assert reply["error"] is None
    assert MEASURED_ONLY not in _sliced(reply)
    assert OWN in _sliced(reply)


def test_the_handler_reply_names_the_holder_of_a_re_pinned_path(repo, monkeypatch):
    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_text("v = 99\n" * 10, encoding="utf-8")
    monkeypatch.setattr(
        rp, "declared_paths_and_held", lambda *a, **kw: ([OWN, FOREIGN], {FOREIGN: ["sess-other"]})
    )
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["repinned_peer_drift"] == [f"{FOREIGN} (held by sess-other)"]


def test_an_unreadable_base_tree_checks_nothing_and_says_so(repo):
    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_text("v = 99\n", encoding="utf-8")
    assert rp.stale_pins(repo, RUN, "0" * 40, [OWN, FOREIGN], SESSION) == ([], [], "base-unreadable")


def test_a_run_without_a_stage_snapshot_reconciles_against_the_measured_record_alone(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    _write_measured(repo, [OWN])
    (repo / FOREIGN).write_text("v = 99\n", encoding="utf-8")
    base = _git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(stage_dirt_snapshot, "read_snapshot", lambda record: None)
    assert rp.stale_pins(repo, RUN, base, [OWN, FOREIGN], SESSION) == ([], [FOREIGN], "reconciled")


def _with_snapshot_candidate(monkeypatch, candidate):
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    monkeypatch.setattr(stage_dirt_snapshot, "read_snapshot", lambda record: {"marker": 1})
    monkeypatch.setattr(stage_dirt_snapshot, "undeclared_edits", lambda *a, **kw: [candidate])
    monkeypatch.setattr(rp, "_declared_provably_clean", lambda *a, **kw: False)
    monkeypatch.setattr(rp, "_without_foreign_claimed", lambda root, found, sid, rid: list(found))
    monkeypatch.setattr(rp, "run_touched_paths", lambda *a, **kw: [candidate])


def test_a_stage_snapshot_path_outside_a_readable_measured_delta_is_not_adopted(repo, monkeypatch):
    _write_measured(repo, [OWN, MEASURED_ONLY])
    _with_snapshot_candidate(monkeypatch, "pkg/foreign_snapshot.py")
    got = rp.undeclared_edits_for_run(repo, RUN, [OWN, FOREIGN], SESSION, PLAN)
    assert got == [MEASURED_ONLY]


def test_a_stage_snapshot_path_is_still_adopted_without_a_measured_record(repo, monkeypatch):
    _with_snapshot_candidate(monkeypatch, "pkg/foreign_snapshot.py")
    got = rp.undeclared_edits_for_run(repo, RUN, [OWN, FOREIGN], SESSION, PLAN)
    assert got == ["pkg/foreign_snapshot.py"]


def test_an_unowned_dirty_path_outside_the_measured_delta_is_listed_unclaimed_not_adopted(repo, monkeypatch):
    _write_measured(repo, [OWN, MEASURED_ONLY])
    _with_snapshot_candidate(monkeypatch, "pkg/unowned_dirt.py")
    adopted, unclaimed = rp.undeclared_split(repo, RUN, [OWN, FOREIGN], SESSION, PLAN)
    assert adopted == [MEASURED_ONLY]
    assert unclaimed == ["pkg/unowned_dirt.py"]


def test_a_measured_path_is_adopted_never_unclaimed(repo, monkeypatch):
    _write_measured(repo, [OWN, MEASURED_ONLY])
    _with_snapshot_candidate(monkeypatch, MEASURED_ONLY)
    adopted, unclaimed = rp.undeclared_split(repo, RUN, [OWN, FOREIGN], SESSION, PLAN)
    assert adopted == [MEASURED_ONLY]
    assert unclaimed == []


def test_the_handler_reply_lists_unowned_dirt_as_unclaimed_and_slices_hold_none_of_it(repo, monkeypatch):
    _write_measured(repo, [OWN, MEASURED_ONLY])
    _with_snapshot_candidate(monkeypatch, "pkg/unowned_dirt.py")
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    monkeypatch.setattr(stage_dirt_snapshot, "read_snapshot", lambda record: 0)
    reply = _prep(repo)
    assert reply["error"] is None
    assert reply["unclaimed_dirt"] == ["pkg/unowned_dirt.py"]
    assert "pkg/unowned_dirt.py" not in _sliced(reply)


def test_a_backslash_form_pin_is_compared_as_its_posix_path(repo):
    _write_measured(repo, [OWN])
    base = _git(repo, "rev-parse", "HEAD").strip()
    assert rp.stale_pins(repo, RUN, base, [OWN, "pkg\\foreign.py"], SESSION) == ([], [], "reconciled")
    (repo / FOREIGN).write_text("v = 99\n", encoding="utf-8")
    assert rp.stale_pins(repo, RUN, base, [OWN, "pkg\\foreign.py"], SESSION) == ([], [FOREIGN], "reconciled")
