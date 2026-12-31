"""land_run lands exactly the tree a measured-rev record carries: an outside-footprint path the record
carries lands with `scope_expanded`, one it omits refuses `landing-tree-differs-from-measured`, and
the product changes a commit would introduce are compared with the record's blobs/removed."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git import commit
from coordinator_core.ops.dispatch_emit import edit_guarded, land_run, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path, record_dir
from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import (  # noqa: F401
    RUN2,
    halted,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_met_over_footprint_breach_incident import (
    C3_PATH,
    C4_PATH,
    LANE,
    LANE_TEST,
    RUN_DIR_ROOT,
    _stage_replanned_run,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_met_refire_lands_its_own_product_changes import _composed
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER_EDIT = "peer_edit.py"  # a measured path the commit omits: no chunk declares it
_VERDICT = {"items": [{"id": "R1", "status": "met", "wired": True, "met_by": ["C3"]}]}


def _record(root, paths, removed=()) -> None:
    """Write the record where the producer does (`state/warp/<run>`)."""
    rec = measured_rev_record_path(root, RUN2)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(
        json.dumps({
            "sha": "0" * 40, "base_sha": "0" * 40, "paths": list(paths), "removed": list(removed), "tree": "0" * 40,
            "blobs": {p: commit.checkin_blob_sha(root, p) for p in paths},
        }),
        encoding="utf-8",
    )


def _stage(root):
    resume = _composed(root)
    token = _stage_replanned_run(root, '  register_rows: ["R2"]\n')
    return resume, token


def test_breach_path_the_record_omits_refuses_naming_it(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH])
    head = _git(halted, "rev-parse", "HEAD")

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is False and out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert set(out["paths"]) == {C4_PATH, LANE, LANE_TEST}
    assert _git(halted, "rev-parse", "HEAD") == head
    assert LANE in _git(halted, "status", "--porcelain", "--", LANE)
    assert land_run._measured_rev_call(RUN2) in out["error"]


def test_the_printed_remeasure_call_names_the_run_and_the_mismatch_remedy_carries_it(repo) -> None:  # noqa: F811
    call = land_run._measured_rev_call(RUN2)
    assert call == f"""coordinator-invoke dispatch.measured_rev '{{"run_id": "{RUN2}", "paths": []}}'"""
    _write(repo, "p.py", "p = 1\n")
    detail = land_run._mismatch_detail(repo, "p.py", {"p.py": "a" * 40}, {}, RUN2)
    assert call in detail and "re-run dispatch.measured_rev" in detail


def test_breach_path_the_record_carries_lands_and_is_disclosed(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH, C4_PATH, LANE, LANE_TEST])

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is True, out.get("paths")
    assert {LANE, LANE_TEST} <= set(widened_paths(halted / RUN_DIR_ROOT / RUN2))
    landed = set(_git(halted, "show", "--name-only", "--format=", out["sha"]).split())
    assert {C3_PATH, LANE, LANE_TEST} <= landed


def test_landing_a_declared_path_the_record_omits_refuses(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH, LANE, LANE_TEST])
    head = _git(halted, "rev-parse", "HEAD")

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is False and out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert out["paths"] == [C4_PATH]
    assert _git(halted, "rev-parse", "HEAD") == head


def test_no_record_keeps_the_silent_withhold(halted, monkeypatch) -> None:  # noqa: F811
    # Only an edit-guarded path is withheld for being outside the footprint.
    monkeypatch.setattr(edit_guarded, "is_edit_guarded", lambda p, root=None: "doctrine" if p == LANE_TEST else None)
    resume, token = _stage(halted)
    journal = own_edit_journal.journal_path(record_dir(halted, RUN2))
    state = measured_rev_record_path(halted, RUN2).parent
    state.mkdir(parents=True, exist_ok=True)  # the dir the record would sit in
    # trap: the empty state dir moves `record_dir` there, so the journal has to follow.
    (state / journal.name).write_bytes(journal.read_bytes())

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is True, out
    assert "scope_expanded" not in out
    assert out["footprint_breach"] == [LANE_TEST]
    landed = set(_git(halted, "show", "--name-only", "--format=", out["sha"]).split())
    assert LANE_TEST not in landed


def test_export_dir_is_reaped_after_a_refusal(halted) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _record(halted, [C3_PATH])
    export = halted / "scratch" / "measured-rev" / RUN2
    export.mkdir(parents=True)
    (export / "x.txt").write_text("x", encoding="utf-8")

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["refused"] == land_run.LANDING_TREE_DIFFERS
    assert not export.exists()


def _blob(root, rel):
    return commit.checkin_blob_sha(root, rel)


def test_mismatch_pins_both_sides(repo) -> None:  # noqa: F811
    _write(repo, "p.py", "p = 1\n")
    _write(repo, "q.py", "q = 1\n")
    record = {"blobs": {"p.py": _blob(repo, "p.py")}, "removed": []}

    assert land_run._measured_mismatch(repo, record, ["p.py"], [], {}) == []
    assert land_run._measured_mismatch(repo, record, ["p.py", "q.py"], [], {}) == ["q.py"]
    assert land_run._measured_mismatch(repo, record, [], [], {}) == []
    _write(repo, "p.py", "p = 2\n")
    assert land_run._measured_mismatch(repo, record, ["p.py"], [], {}) == ["p.py"]
    assert land_run._measured_mismatch(repo, record, [], [], {}) == ["p.py"]


def test_mismatch_tolerates_a_recorded_path_already_at_head(repo) -> None:  # noqa: F811
    record = {"blobs": {"README.md": _blob(repo, "README.md")}, "removed": []}

    assert land_run._measured_mismatch(repo, record, [], [], {}) == []


def test_mismatch_compares_removals(repo) -> None:  # noqa: F811
    record = {"blobs": {}, "removed": ["README.md"]}

    assert land_run._measured_mismatch(repo, record, [], ["README.md"], {}) == []
    assert land_run._measured_mismatch(repo, record, [], [], {}) == ["README.md"]
    assert land_run._measured_mismatch(repo, {"blobs": {}, "removed": []}, [], ["README.md"], {}) == ["README.md"]


def test_omitted_path_holding_the_measured_bytes_is_satisfied_and_other_bytes_refuse_naming_the_omission(repo) -> None:  # noqa: F811
    _write(repo, "p.py", "p = 1\n")
    blob = _blob(repo, "p.py")
    record = {"blobs": {"p.py": blob}, "removed": []}

    assert land_run._measured_mismatch(repo, record, [], [], {}) == []
    _write(repo, "p.py", "p = 2\n")
    assert land_run._measured_mismatch(repo, record, [], [], {}) == ["p.py"]
    _write(repo, "p.py", "p = 1\n")
    detail = land_run._mismatch_detail(repo, "p.py", record["blobs"], {}, RUN2, omitted=True)

    assert f"measured {blob}, landing {blob}" in detail
    assert "<end of file>" not in detail
    assert "the commit omits this path" in detail and "bytes are identical" in detail


def test_detail_names_the_line_ending_cause_when_every_line_is_equal(repo) -> None:  # noqa: F811
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir

    _write(repo, "p.py", "a = 1\nb = 2\n")
    common = resolve_git_common_dir(repo)
    landing = git_objects.write_object(common, b"blob", b"a = 1\nb = 2\n")
    crlf = git_objects.write_object(common, b"blob", b"a = 1\r\nb = 2\r\n")
    nonl = git_objects.write_object(common, b"blob", b"a = 1\nb = 2")

    by_eol = land_run._mismatch_detail(repo, "p.py", {"p.py": crlf}, {"p.py": landing})
    by_newline = land_run._mismatch_detail(repo, "p.py", {"p.py": nonl}, {"p.py": landing})

    assert crlf in by_eol and landing in by_eol and "line endings differ" in by_eol and "<end of file>" not in by_eol
    assert "the trailing newline differs" in by_newline and "<end of file>" not in by_newline


def test_equal_full_blob_id_in_the_landing_set_never_refuses(repo) -> None:  # noqa: F811
    _write(repo, "p.py", "p = 1\n")
    blob = _blob(repo, "p.py")
    record = {"blobs": {"p.py": blob}, "removed": []}

    assert land_run._measured_mismatch(repo, record, ["p.py"], [], {"p.py": blob}) == []
    assert land_run._measured_mismatch(repo, record, ["p.py"], [], {}) == []


def test_settled_blob_overrides_the_worktree_blob(repo) -> None:  # noqa: F811
    _write(repo, "p.py", "p = 1\n")
    record = {"blobs": {"p.py": "a" * 40}, "removed": []}

    assert land_run._measured_mismatch(repo, record, ["p.py"], [], {"p.py": "a" * 40}) == []


def test_omitted_path_a_live_peer_holds_names_the_peer_and_never_advises_a_whole_hand_commit(halted, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _write(halted, PEER_EDIT, "peer = 1\n")
    _record(halted, [C3_PATH, C4_PATH, LANE, LANE_TEST, PEER_EDIT])
    _write(halted, PEER_EDIT, "peer = 2\n")
    asked = []

    def peers(root, paths, *a, **k):
        asked.append(list(paths))
        return {p: "live peer run ask-20261109T000000-69bc98" for p in paths}

    monkeypatch.setattr(land_run, "_live_peer_holders", peers)
    head = _git(halted, "rev-parse", "HEAD")

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["committed"] is False and out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert PEER_EDIT in asked[0] and out["paths"] == [PEER_EDIT]
    assert "held by live peer run ask-20261109T000000-69bc98" in out["error"]
    assert "hand-commit this path whole" not in out["error"] and "or hand-commit" not in out["error"]
    assert _git(halted, "rev-parse", "HEAD") == head


def test_omitted_path_no_live_peer_holds_still_refuses_with_the_remeasure_remedy(halted, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _write(halted, PEER_EDIT, "peer = 1\n")
    _record(halted, [C3_PATH, C4_PATH, LANE, LANE_TEST, PEER_EDIT])
    _write(halted, PEER_EDIT, "peer = 2\n")
    monkeypatch.setattr(land_run, "_live_peer_holders", lambda *a, **k: {})

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert "held by" not in out["error"]
    assert land_run._measured_rev_call(RUN2) in out["error"] and out["paths"] == [PEER_EDIT]


def test_live_peer_holders_names_the_run_from_the_claim_scan_else_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import warp_run_deliverable

    held = {"a.py": {"sid-b", "sid-a"}, "b.py": {"sid-c"}}
    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: held)
    seen = {}

    def scan(root, paths, *a) -> dict[str, list[tuple[str, str, str]]]:
        seen["paths"] = list(paths)
        return {"a.py": [("t", "ask-2", "sid-a"), ("t", "ask-1", "sid-b")]}

    monkeypatch.setattr(warp_run_deliverable, "_live_claim_scan", scan)
    out = land_run._live_peer_holders(tmp_path, ["a.py", "b.py"], "me", "run", None, None, None, None, ())

    assert out == {"a.py": "live peer run ask-1, ask-2", "b.py": "live peer session sid-c"}
    assert sorted(seen["paths"]) == ["a.py", "b.py"]

    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: {})
    assert land_run._live_peer_holders(tmp_path, ["a.py"], "me", "run", None, None, None, None, ()) == {}
