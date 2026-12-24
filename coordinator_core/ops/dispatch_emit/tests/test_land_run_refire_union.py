"""land_run's landing set carries the run's refire own-delta union: a path only a prior attempt recorded lands, a peer's hunk stays out, a refused path is named and never committed whole."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops.dispatch_emit import co_tenant_owner, land_run, own_edit_journal, shell_edit_window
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
    assert {MOD, TEST, DECLARED} <= set(prod._tree(repo, out["sha"]))


def test_an_unrecorded_untracked_file_is_not_landed_with_the_union(repo) -> None:
    prod._write(repo, MOD, "VALUE = 7\n")
    prod._write(repo, "src/peer_untracked.py", "PEER = 1\n")
    _kept(repo, **{MOD: "VALUE = 7\n"})

    out = _land(repo)

    assert out["committed"] is True, out
    assert MOD in prod._tree(repo, out["sha"])
    assert "src/peer_untracked.py" not in _committed_versions(repo, "src/peer_untracked.py")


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


def test_a_hand_line_beside_a_peer_hunk_in_a_declared_path_is_in_no_commit(repo, monkeypatch) -> None:
    prod._write(repo, SHARED, _shared_text())
    prod._git(["add", SHARED], repo)
    prod._git(["commit", "-q", "-m", "shared"], repo)
    prod._write(repo, SHARED, _shared_text({2: "PEER", 5: "HAND", 8: "OWN"}))
    own_edit_journal.append(record_dir(repo, RUN), SHARED, "edit", "line8", "OWN")
    own_edit_journal.append(record_dir(repo, PEER), SHARED, "edit", "line2", "PEER")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )
    prod._author(repo, DECLARED, "a = 1\n")
    prod._ask_script(repo, DECLARED, SHARED)
    prod._record_dir(repo)

    out = prod._land(repo)

    committed = _committed_versions(repo, SHARED)
    assert "HAND" not in committed, out
    assert "PEER" not in committed, out


def test_a_union_refused_path_is_named_withheld_with_its_reason_and_never_committed_whole(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import refire_own_delta_union as rodu

    prod._write(repo, MOD, "VALUE = 7\n")
    _kept(repo, **{MOD: "VALUE = 7\n"})
    real = rodu.own_delta_union

    def refusing(root, run_id, **kw):
        got = real(root, run_id, **kw)
        entry = got.paths.pop(MOD)
        got.refused[MOD] = rodu.UnionEntry(MOD, None, entry.blob, entry.source, entry.run_id, "a peer hunk overlaps the run's")
        return got

    monkeypatch.setattr(rodu, "own_delta_union", refusing)

    out = _land(repo)

    assert out["committed"] is True, out
    assert not _committed_versions(repo, MOD)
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


REVIEW = ".coordinator-local/subagent-share/s/coordinator-code-reviewer.a1.md"
NOTES = "src/notes.txt"


def _reworded_run(
    root, *, measured: str, worktree: str, ledger: bool = True, owned: bool = False, post: str | None = None,
    wrote: str | None = None, then_reworded: bool = False, printed: str | None = None, rewrote: str | None = None,
) -> dict:
    """A run whose journal holds only its line-2 edit and whose measured record is ``measured``; its review
    ledger, when ``ledger``, records the reword of line 8 to ``OWN reworded``; ``post``, when given, is the
    ``kept.json`` ``post_checkpoint`` image of the path; ``wrote``, when given, is journaled as a whole-file
    write in place of the line-2 edit, ``rewrote`` journals a second whole-file write after it, as its edit hook does, and
    ``then_reworded`` journals the line-8 reword after it; ``printed``,
    when given, is the run's write print of the path; ``owned`` authors the worktree file instead of only
    writing it. Returns the land reply."""
    prod._write(root, NOTES, _shared_text())
    prod._git(["add", NOTES], root)
    prod._git(["commit", "-q", "-m", "notes"], root)
    base = prod._git(["rev-parse", f"HEAD:{NOTES}"], root).strip()
    edit = ("edit", "line2", "OWN2") if wrote is None else ("write", "", wrote)
    own_edit_journal.append(record_dir(root, RUN), NOTES, *edit)
    if rewrote is not None:
        for entry in shell_edit_window.step_entries(wrote, wrote, rewrote):
            own_edit_journal.append(record_dir(root, RUN), NOTES, entry["kind"], entry["old"], entry["new"])
    if then_reworded:
        own_edit_journal.append(record_dir(root, RUN), NOTES, "edit", "OWN8", "OWN reworded")
    prod._author(root, DECLARED, "a = 1\n")
    prod._ask_script(root, DECLARED)
    prod._record_dir(root)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    manifest = json.loads((root / record / "manifest.json").read_text(encoding="utf-8"))
    manifest["write_baseline"] = {NOTES: base}
    prod._write(root, f"{record}/manifest.json", json.dumps(manifest))
    blobs = {NOTES: _blob(root, measured), DECLARED: _blob(root, "a = 1\n")}
    prod._write(root, f"{record}/measured-rev.json", json.dumps({"blobs": blobs, "removed": []}))
    (prod._author if owned else prod._write)(root, NOTES, worktree)
    if post is not None:
        doc = {"chunks": {}, "post_checkpoint": {NOTES: _blob(root, post)}}
        prod._write(root, f"{record}/kept.json", json.dumps(doc))
    if printed is not None:
        prod._write(root, f"{record}/write_prints.json", json.dumps({NOTES: _blob(root, printed)}))
    sidecars = []
    if ledger:
        rows = [{"id": "finding-1", "file": NOTES, "before": "line8", "after": "OWN reworded", "verified": True}]
        prod._write(
            root, REVIEW,
            "---\nfindings_ledger: {rows: 1, applied: 1}\n---\n\n## Findings Ledger\n\n```json\n"
            + json.dumps(rows) + "\n```\n",
        )
        sidecars = [REVIEW]
    return prod._land(root, inline_review={**prod.REVIEWED, "wave_sidecar_paths": sidecars})


def _committed_versions(root, path: str = NOTES) -> str:
    return prod._git(["log", "--all", "-p", "--", path], root)


REWORDED = {2: "OWN2", 8: "OWN reworded"}
FIRST_WORDING = {2: "OWN2", 8: "OWN8"}


def test_an_own_reword_the_journal_does_not_hold_commits_the_reworded_line(repo) -> None:
    reworded = _shared_text(REWORDED)

    out = _reworded_run(repo, measured=reworded, worktree=reworded)

    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{NOTES}"], repo) == reworded


@pytest.mark.parametrize("record", ["journal", "whole-write"])
def test_an_own_reword_a_record_names_the_run_as_writer_of_commits(repo, record) -> None:
    reworded = _shared_text(REWORDED)
    held = {"then_reworded": True} if record == "journal" else {"rewrote": reworded, "printed": reworded}

    out = _reworded_run(
        repo, measured=reworded, worktree=reworded, ledger=False, post=reworded, wrote=_shared_text(FIRST_WORDING),
        **held,
    )

    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{NOTES}"], repo) == reworded


@pytest.mark.parametrize("measured_wording", [FIRST_WORDING, REWORDED], ids=["measured-first", "measured-reworded"])
def test_an_own_reword_held_only_in_post_checkpoint_refuses(repo, measured_wording) -> None:
    reworded = _shared_text(REWORDED)

    out = _reworded_run(
        repo, measured=_shared_text(measured_wording), worktree=reworded, ledger=False, post=reworded,
        wrote=_shared_text(FIRST_WORDING),
    )

    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    for named in (NOTES, "OWN reworded", "no record of this run holds", "kept.json post_checkpoint"):
        assert named in out["error"], out


def test_a_peer_rewrite_of_the_same_line_no_record_holds_refuses(repo) -> None:
    peered = _shared_text({2: "OWN2", 8: "PEER"})

    out = _reworded_run(
        repo, measured=peered, worktree=peered, ledger=False, post=peered, wrote=_shared_text(FIRST_WORDING)
    )

    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert NOTES in out["error"] and "PEER" in out["error"], out
    assert "PEER" not in _committed_versions(repo), out


def test_a_peer_edit_after_the_post_checkpoint_record_is_in_no_commit(repo) -> None:
    reworded = _shared_text(REWORDED)
    peered = _shared_text({**REWORDED, 8: "OWN reworded PEER"})

    out = _reworded_run(repo, measured=reworded, worktree=peered, ledger=False, post=reworded)

    assert out.get("committed") or out.get("refused"), out
    assert "PEER" not in _committed_versions(repo)


def test_a_recorded_own_line_the_post_checkpoint_record_lacks_refuses(repo) -> None:
    reworded = _shared_text(REWORDED)

    out = _reworded_run(
        repo, measured=_shared_text({**REWORDED, 4: "OWN other"}), worktree=reworded, ledger=False, post=reworded
    )

    assert out.get("committed") is not True, out
    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert "OWN other" in out["error"], out


@pytest.mark.parametrize("line", [5, 9])
def test_a_line_only_the_post_checkpoint_record_holds_is_in_no_commit(repo, line) -> None:
    """A session with no run record edits another line before the halt, so only ``post_checkpoint`` holds it."""
    reworded = _shared_text(REWORDED)
    peered = _shared_text({**REWORDED, line: "PEER"})

    out = _reworded_run(
        repo, measured=reworded, worktree=peered, ledger=False, post=peered, wrote=_shared_text(FIRST_WORDING),
        then_reworded=True,
    )

    assert "PEER" not in _committed_versions(repo), out
    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{NOTES}"], repo) == reworded


@pytest.mark.parametrize("line", [5, 8, 9])
def test_a_peer_line_the_measured_record_also_holds_is_in_no_commit(repo, line) -> None:
    """A session with no run record writes a line the run never recorded, before the run is measured and halted."""
    peered = _shared_text({2: "OWN2", line: "PEER"})

    out = _reworded_run(repo, measured=peered, worktree=peered, ledger=False, post=peered)

    assert "PEER" not in _committed_versions(repo), out
    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert NOTES in out["error"] and "PEER" in out["error"], out


@pytest.mark.parametrize("at", [7, 8])
def test_a_line_added_beside_the_reword_held_only_in_post_checkpoint_refuses(repo, at) -> None:
    """A session with no run record adds a line next to the line the run wrote and then reworded."""
    wrote = _shared_text({2: "OWN2", 8: "OWN8"})
    rows = _shared_text(REWORDED).splitlines(True)
    rows.insert(at, "PEER\n")
    peered = "".join(rows)

    out = _reworded_run(repo, measured=wrote, worktree=peered, ledger=False, owned=True, post=peered, wrote=wrote)

    assert "PEER" not in _committed_versions(repo), out
    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert NOTES in out["error"] and "PEER" in out["error"], out


@pytest.mark.parametrize("rewritten", [False, True], ids=["print-only", "whole-write"])
def test_a_rewrap_of_an_own_line_commits_only_when_a_whole_file_write_holds_it(repo, rewritten) -> None:
    wrote = _shared_text({2: "OWN2", 8: "OWN one two"})
    rewrapped = _shared_text({2: "OWN2", 8: "OWN one\ntwo"})

    out = _reworded_run(
        repo, measured=wrote, worktree=rewrapped, ledger=False, owned=True, post=rewrapped, wrote=wrote,
        printed=rewrapped, rewrote=rewrapped if rewritten else None,
    )

    if rewritten:
        assert out["committed"] is True, out
        assert prod._git(["show", f"HEAD:{NOTES}"], repo) == rewrapped
    else:
        assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
        assert NOTES in out["error"] and "two" in out["error"], out


@pytest.mark.parametrize("owned", [False, True])
def test_a_reword_no_run_record_holds_refuses(repo, owned) -> None:
    reworded = _shared_text(REWORDED)

    out = _reworded_run(repo, measured=reworded, worktree=reworded, ledger=False, owned=owned)

    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    for named in (NOTES, "OWN reworded", "no record of this run holds", "kept.json post_checkpoint"):
        assert named in out["error"], out


@pytest.mark.parametrize("peer_line_measured", [False, True])
def test_a_peer_edit_on_the_reworded_line_is_in_no_commit(repo, peer_line_measured) -> None:
    peered = _shared_text({**REWORDED, 8: "OWN reworded PEER"})

    out = _reworded_run(repo, measured=peered if peer_line_measured else _shared_text(REWORDED), worktree=peered)

    assert out.get("committed") or out.get("refused"), out
    assert "PEER" not in _committed_versions(repo)


@pytest.mark.parametrize("owned", [False, True])
def test_a_recorded_own_line_lost_with_no_own_replacement_refuses(repo, owned) -> None:
    both = _shared_text({**REWORDED, 4: "OWN other"})

    out = _reworded_run(repo, measured=both, worktree=both, owned=owned)

    assert out.get("committed") is not True, out
    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert "OWN other" in out["error"], out


PRED = "ask-20261210T000000-bbbbbb"


def _rows(edits: dict, *, inserted: str = "") -> str:
    rows = _shared_text(edits).splitlines(True)
    if inserted:
        rows.insert(1, f"{inserted}\n")
    return "".join(rows)


def _resumed_run(root, *, measured: str, worktree: str, peer_line: str = "", baseline: str | None = None) -> dict:
    """A resumed run whose write baseline holds the earlier attempt's line-8 edit, the first attempt's baseline
    being ``baseline`` (default: the committed file). Its journal holds the line-9 edit only; its kept chunk and
    measured record hold ``measured``; its withheld own-delta blob lacks the line
    ``IMPORT`` inserted after line 1. ``peer_line`` is journaled by PEER as its edit of line 4."""
    prod._write(root, NOTES, _shared_text())
    prod._git(["add", NOTES], root)
    prod._git(["commit", "-q", "-m", "notes"], root)
    own_edit_journal.append(record_dir(root, PRED), NOTES, "edit", "line8", "OWN8")
    own_edit_journal.append(record_dir(root, RUN), NOTES, "edit", "line9", "OWN9")
    if peer_line:
        own_edit_journal.append(record_dir(root, PEER), NOTES, "edit", "line4", peer_line)
    prod._author(root, DECLARED, "a = 1\n")
    prod._ask_script(root, DECLARED)
    prod._record_dir(root)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    prod._write(root, f"{record}/run.json", json.dumps({"run_id": RUN, "resumed_from": PRED}))
    first = {"write_baseline": {NOTES: _blob(root, _shared_text() if baseline is None else baseline)}}
    prod._write(root, f"{RECORD_DIR_ROOT}/{PRED}/manifest.json", json.dumps(first))
    manifest = json.loads((root / record / "manifest.json").read_text(encoding="utf-8"))
    manifest["write_baseline"] = {NOTES: _blob(root, _rows({8: "OWN8"}))}
    prod._write(root, f"{record}/manifest.json", json.dumps(manifest))
    blobs = {NOTES: _blob(root, measured), DECLARED: _blob(root, "a = 1\n")}
    prod._write(root, f"{record}/measured-rev.json", json.dumps({"blobs": blobs, "removed": []}))
    _kept(root, **{NOTES: measured})
    withheld = {NOTES: {"blob": _blob(root, _rows({8: "OWN8", 9: "OWN9"}))}}
    prod._write(root, f"{record}/withheld-own-delta.json", json.dumps({"paths": withheld}))
    prod._write(root, NOTES, worktree)
    return prod._land(root)


def _accept_call(error: str) -> dict:
    return json.loads(error.split("dispatch.restore_evicted '", 1)[1].rsplit("'", 1)[0])


def _accept(root, call: dict) -> dict:
    from coordinator_core.ops.dispatch_emit.restore_evicted_op import _handler

    return _handler(call, root)


def test_a_listed_line_is_cut_at_120_characters(repo) -> None:
    final = _rows({8: "OWN8", 9: "OWN9"}, inserted="X" * 200)

    refused = _resumed_run(repo, measured=final, worktree=final)

    assert f"'{'X' * 120}'" in refused["error"], refused
    assert "X" * 121 not in refused["error"], refused


def test_an_unrecorded_line_refuses_and_lands_once_accepted(repo) -> None:
    final = _rows({8: "OWN8", 9: "OWN9"}, inserted="IMPORT")

    refused = _resumed_run(repo, measured=final, worktree=final)

    assert refused["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, refused
    assert f"+ {NOTES}:2: 'IMPORT' (not in the first attempt's" in refused["error"], refused
    assert "IMPORT" not in _committed_versions(repo)

    accepted = _accept(repo, _accept_call(refused["error"]))
    out = prod._land(repo)

    assert "recorded" in accepted, accepted
    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{NOTES}"], repo) == final


@pytest.mark.parametrize("when", ["before-the-run", "during-the-run"])
def test_an_unclaimed_hand_written_line_is_in_no_commit(repo, when) -> None:
    final = _rows({3: "HAND", 8: "OWN8", 9: "OWN9"})

    out = _resumed_run(
        repo, measured=final, worktree=final,
        baseline=_rows({3: "HAND", 8: "OWN8"}) if when == "before-the-run" else None,
    )

    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    already = "already in the first attempt's write baseline" if when == "before-the-run" else "not in the first attempt's"
    assert f"+ {NOTES}:3: 'HAND' ({already}" in out["error"], out
    assert "HAND" not in _committed_versions(repo)


@pytest.mark.parametrize("stage", ["before-acceptance", "after-acceptance"])
def test_a_line_added_after_the_list_was_made_refuses(repo, stage) -> None:
    final = _rows({8: "OWN8", 9: "OWN9"}, inserted="IMPORT")
    call = _accept_call(_resumed_run(repo, measured=final, worktree=final)["error"])
    if stage == "after-acceptance":
        _accept(repo, call)
    prod._write(repo, NOTES, final + "LATER\n")

    accepted = _accept(repo, call) if stage == "before-acceptance" else None
    out = prod._land(repo)

    if accepted is not None:
        assert "changed since the lines were listed" in accepted["refused"], accepted
    assert out.get("committed") is not True, out
    assert "LATER" not in _committed_versions(repo)


def test_a_line_typed_by_hand_before_the_runs_edit_is_in_no_commit_and_is_listed(repo) -> None:
    """The run's Edit elsewhere leaves a write print of the whole file, hand-typed line included."""
    final = _rows({3: "HAND", 8: "OWN8", 9: "OWN9"})
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/write_prints.json", json.dumps({NOTES: _blob(repo, final)}))

    out = _resumed_run(repo, measured=final, worktree=final)

    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert f"+ {NOTES}:3: 'HAND'" in out["error"], out
    assert "HAND" not in _committed_versions(repo)


def test_the_terminal_commit_measured_blob_supply_commits_no_hand_typed_line(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import measured_rev
    from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit_no_write_baseline_own_edits as tc
    from coordinator_core.session import touch_record

    root = tc._build(tmp_path, monkeypatch)
    target = root / tc.DECLARED
    target.write_text("a = 1\nb = 3\nh = 9  # hand\n", encoding="utf-8")
    touch_record.append_event(
        touch_record.sink_path(tc.session_dir_for(root / ".git", tc.SELF)), session_id=tc.SELF, agent_id=None,
        verb="T", path=tc.DECLARED, content_hash=touch_record.compute_content_hash(target), kind="w",
    )
    measured_rev.measured_rev(tc.RUN, [tc.DECLARED], root)
    target.write_text("a = 1\nb = 3\nh = 9  # hand\nc = 4  # peer\n", encoding="utf-8")

    out = tc._fire(root, tc.DECLARED)

    assert "measured_blob_landed" not in out, out
    assert "h = 9  # hand" not in tc._git(["show", f"HEAD:{tc.DECLARED}"], root)


def test_a_peer_claimed_hunk_beside_a_resumed_runs_hunks_is_in_no_commit(repo, monkeypatch) -> None:
    peered = _rows({4: "PEER", 8: "OWN8", 9: "OWN9"}, inserted="IMPORT")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER,) if r != exclude_run_id)
    )

    out = _resumed_run(repo, measured=peered, worktree=peered, peer_line="PEER")

    assert out.get("committed") or out.get("refused"), out
    assert "PEER" not in _committed_versions(repo), out


def test_a_resumed_runs_measured_line_missing_from_the_worktree_refuses(repo) -> None:
    final = _rows({8: "OWN8", 9: "OWN9"}, inserted="IMPORT")

    out = _resumed_run(repo, measured=final, worktree=_rows({8: "OWN8", 9: "OWN9"}))

    assert out.get("committed") is not True, out
    assert out["refused"] == land_run.LANDING_TREE_DIFFERS, out
    assert NOTES in out["error"], out


def test_accept_blobs_without_hand_edit_paths_refuses(repo) -> None:
    with pytest.raises(CallerFacingValidationError, match="accept_blobs needs hand_edit_paths"):
        _accept(repo, {"run_id": RUN, "accept_blobs": {NOTES: "x"}})
