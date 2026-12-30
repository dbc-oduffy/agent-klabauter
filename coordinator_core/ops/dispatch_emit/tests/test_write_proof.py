"""write_proof: every landing route takes only bytes a record shows the run wrote, and the printed acceptance works."""

from __future__ import annotations

import json
import re

import pytest

from coordinator_core.ops.dispatch_emit import (
    co_tenant_owner, hand_edit_record, land_deadline, land_remainder, land_remainder_snapshot, land_run, own_edit_journal, restore_evicted_op, terminal_commit,
    write_baseline,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_undeclared_and_created_files_land_only_with_proof import OWN, _own_edit, _seed, _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SECOND = "pkg/second.py"
PEER = "ask-20261221T000000-9723ea"
BASE = "".join(f"line{i}\n" for i in range(1, 13))
REFUSED = "no-record-of-a-run-write"


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(land_deadline, "LAND_BUDGET_SECS", None)  # these tests judge what lands, not how fast
    for module in (land_run, terminal_commit):
        monkeypatch.setattr(module, "_ledger_gate", lambda *a, **k: (None, None, []), raising=False)
        monkeypatch.setattr(module, "_new_red_gate", lambda *a, **k: {}, raising=False)


def _two_files(root) -> None:
    _seed(root)
    prod._write(root, SECOND, BASE)
    prod._git(["add", SECOND], root)
    prod._git(["commit", "-q", "-m", "second"], root)


def _journal(root, rel: str, old: str, new: str, run: str = RUN) -> None:
    own_edit_journal.append(record_dir(root, run), rel, "edit", old, new)


def _baselined(root, *paths: str) -> None:
    """The stage recorded what these paths held, so every later change counts as made since the run began."""
    manifest = record_dir(root, RUN) / "manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["write_baseline"] = dict(write_baseline.capture(root, list(paths)))
    manifest.write_text(json.dumps(doc), encoding="utf-8")


def _peer_claims(root, monkeypatch, old: str, new: str) -> None:
    _journal(root, SECOND, old, new, PEER)
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (PEER,) if path == SECOND else (),
    )


def _accept_call(text: str) -> dict:
    return json.loads(re.search(r"dispatch\.restore_evicted '(\{.*?\})'", text, re.S).group(1))


def _accept(root, text: str) -> dict:
    out = restore_evicted_op._handler(_accept_call(text), repo_root=root)
    assert "refused" not in out, out
    return out


def _at_head(root, rel: str) -> str:
    return prod._git(["show", f"HEAD:{rel}"], root)


def _terminal(root, **extra) -> dict:
    params = {
        "script_path": prod.SCRIPT, "incomplete_chunks": [], "inline_review": dict(prod.REVIEWED),
        "session_id": prod.SELF, "run_id": RUN, **extra,
    }
    return terminal_commit._handler(params, repo_root=root / ".git")


@pytest.fixture
def old_path(monkeypatch):
    monkeypatch.setattr(terminal_commit, "_landing_impl", lambda: "old")


# ---- a call of another run that overlapped the change is named in the landing result


@pytest.mark.parametrize("land", [prod._land, _terminal], ids=["land_run", "terminal_commit"])
def test_the_landing_names_the_run_whose_undeclared_overlap_was_ruled_out(repo, old_path, land) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN)
    _own_edit(repo)
    for rel in (OWN, SECOND):
        hand_edit_record.record_overlap(record_dir(repo, RUN), rel, [PEER])

    out = land(repo)

    assert out["committed"] is True, out
    assert out["shell_overlaps"] == [f"{OWN}: overlapped by run {PEER}, not declared there"], out


# ---- the old landing path asks the same proof


def test_terminal_commit_never_lands_a_line_no_record_shows_the_run_wrote(repo, old_path) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _baselined(repo, OWN, SECOND)
    _own_edit(repo)
    _journal(repo, SECOND, "line3", "OWN3")
    prod._author(repo, SECOND, BASE.replace("line3", "OWN3").replace("line9", "STRAY9"))

    out = _terminal(repo)

    assert "STRAY9" not in _at_head(repo, SECOND), out
    assert out["refused"] == REFUSED and out["unlanded_paths"] == [SECOND], out
    assert "STRAY9" in out["error"] and "OWN3" not in out["error"], out
    assert 0 < out["error"].find("dispatch.land_run") < out["error"].find("dispatch.restore_evicted"), out

    _accept(repo, out["error"])
    again = _terminal(repo)

    assert again["committed"] is True, again
    assert "STRAY9" in _at_head(repo, SECOND) and _at_head(repo, OWN) == "a = 2\n"


def test_the_route_the_refusal_names_first_lands_only_the_runs_own_lines(repo, old_path) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _baselined(repo, OWN, SECOND)
    _own_edit(repo)
    _journal(repo, SECOND, "line3", "OWN3")
    prod._author(repo, SECOND, BASE.replace("line3", "OWN3").replace("line9", "PEER9"))
    assert f"own lines of {SECOND}" in _terminal(repo)["error"]

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _at_head(repo, SECOND) == BASE.replace("line3", "OWN3"), out


def test_the_printed_acceptance_works_for_a_measured_blob_the_tree_no_longer_holds(repo, old_path, monkeypatch) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line9", "MEASURED9"))
    blob = prod._git(["hash-object", "-w", SECOND], repo).strip()
    prod._write(repo, SECOND, BASE.replace("line9", "LATER9"))
    monkeypatch.setattr(terminal_commit, "_measured_blob_supply", lambda *a, **k: {SECOND: blob})

    out = _terminal(repo)
    assert out["refused"] == REFUSED and "MEASURED9" in out["error"], out
    _accept(repo, out["error"])
    again = _terminal(repo)

    assert again["committed"] is True, again
    assert "MEASURED9" in _at_head(repo, SECOND) and "LATER9" in (repo / SECOND).read_text(encoding="utf-8")


@pytest.mark.parametrize("route", ["review_residue", "undeclared_deletion"])
def test_terminal_commit_judges_a_path_whichever_route_added_it(repo, old_path, monkeypatch, route) -> None:  # noqa: F811
    from types import SimpleNamespace

    _two_files(repo)
    _stage(repo, OWN)
    _own_edit(repo)
    if route == "review_residue":
        prod._write(repo, SECOND, BASE.replace("line9", "STRAY9"))
        monkeypatch.setattr(
            terminal_commit, "_review_edit_verdict",
            lambda *a, **k: SimpleNamespace(land=(SECOND,), halt={}, unanswerable=None),
        )
    else:
        (repo / SECOND).unlink()
        monkeypatch.setattr(terminal_commit, "_run_owned_dirt", lambda *a, **k: ([], [SECOND]))

    out = _terminal(repo)
    assert out["refused"] == REFUSED and out["unlanded_paths"] == [SECOND], out
    assert _at_head(repo, SECOND) == BASE
    _accept(repo, out["error"])
    again = _terminal(repo)

    assert again["committed"] is True, again
    assert SECOND in prod._git(["show", "--name-only", "--format=", again["sha"]], repo).split()


def test_land_run_judges_a_path_a_late_route_added(repo, monkeypatch) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN)
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line9", "STRAY9"))
    monkeypatch.setattr(land_run, "_needed_path_gate", lambda *a, **k: ([SECOND], None))

    out = prod._land(repo)
    assert out["refused"] == REFUSED and out["unlanded_paths"] == [SECOND], out
    assert _at_head(repo, SECOND) == BASE
    _accept(repo, out["error"])
    again = prod._land(repo)

    assert again["committed"] is True, again
    assert "STRAY9" in _at_head(repo, SECOND)


@pytest.mark.parametrize("stray", ["added", "deleted", "none"])
def test_a_stray_hunk_beside_a_rewritten_own_line_needs_an_acceptance(repo, stray) -> None:  # noqa: F811
    """The journaled line was reworded since, so the landing stages every hunk made since the stage and leaves out the one already there."""
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    prod._write(repo, SECOND, BASE.replace("line12", "BEFORE12"))
    _baselined(repo, OWN, SECOND)
    _own_edit(repo)
    _journal(repo, SECOND, "line3\n", "OWN3\nOWN3b\n")
    text = BASE.replace("line3\n", "OWN3\n" if stray == "none" else "OWN3\nOWN3c\n")
    text = text.replace("line9\n", {"added": "line9\nSTRAY9\n", "deleted": "", "none": "line9\n"}[stray])
    prod._author(repo, SECOND, text.replace("line12", "BEFORE12"))

    out = prod._land(repo)
    if stray == "none":
        assert out["committed"] is True and _at_head(repo, SECOND) == text, out
        return
    assert _at_head(repo, SECOND) == BASE, out
    assert out["refused"] == REFUSED and out["unlanded_paths"] == [SECOND], out
    assert ("STRAY9" if stray == "added" else "line9") in out["error"], out
    _accept(repo, out["error"])
    again = prod._land(repo)

    assert again["committed"] is True, again
    assert _at_head(repo, SECOND) == text, again


def test_terminal_commit_lands_a_run_whose_every_edit_is_journaled(repo, old_path) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN)
    _own_edit(repo)

    out = _terminal(repo)

    assert out["committed"] is True, out
    assert _at_head(repo, OWN) == "a = 2\n"


# ---- a path whose own image was refused never lands whole


@pytest.mark.parametrize("declared", [(OWN, SECOND), (OWN,)], ids=["declared", "undeclared"])
@pytest.mark.parametrize("worktree", ["deletes-a-committed-line", "line-journaled-elsewhere"])
def test_a_refused_own_image_never_lands_the_whole_file(repo, worktree, declared) -> None:  # noqa: F811
    """The journaled edit replaces a line HEAD does not hold, so it does not replay."""
    _two_files(repo)
    _stage(repo, *declared)
    _own_edit(repo)
    _journal(repo, SECOND, "gone\n", "OWN5\n")
    lines = BASE.replace("line5\n", "OWN5\n")
    lines = lines.replace("line10\n", "") if worktree.startswith("deletes") else lines.replace("line10\n", "line10\nOWN5\n")
    prod._write(repo, SECOND, lines)

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _at_head(repo, SECOND) == BASE, out
    assert SECOND in out["withheld"] and out["unlanded_paths"] == [SECOND], out

    _accept(repo, out["unlanded_remedy"])
    again = prod._land(repo)

    assert again["committed"] is True and _at_head(repo, SECOND) == lines, again


def test_a_line_typed_into_a_file_the_run_created_stays_out(repo) -> None:  # noqa: F811
    _two_files(repo)
    new = "pkg/fresh.py"
    _stage(repo, OWN, new)
    base = prod._git(["rev-parse", "HEAD"], repo).strip()
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"run_id": RUN, "run_base_sha": base}))
    _own_edit(repo)
    own_edit_journal.append(record_dir(repo, RUN), new, "write", "", "f = 1\n")
    prod._write(repo, new, "f = 1\nstray = 2\n")

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _at_head(repo, new) == "f = 1\n", out


# ---- inherited paths


@pytest.mark.parametrize("journaled", [False, True])
def test_an_inherited_path_lands_only_with_the_predecessors_record(repo, monkeypatch, journaled) -> None:  # noqa: F811
    _two_files(repo)
    before = "plan-20261020T100000-bbbbbb"
    prod._write(repo, f"{RECORD_DIR_ROOT}/{before}/run.json", json.dumps({"run_id": before}))
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"run_id": RUN, "resumed_from": before}))
    _stage(repo, OWN)
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line3", "OLD3"))
    if journaled:
        _journal(repo, SECOND, "line3", "OLD3", before)
    monkeypatch.setattr(land_run, "inherited_scope", lambda *a, **k: {SECOND: "completed-row"})

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert ("OLD3" in _at_head(repo, SECOND)) is journaled, out
    assert (SECOND in out.get("unlanded_paths", [])) is not journaled, out


# ---- deletions, evicted blobs, an unreadable manifest


@pytest.mark.parametrize("recorded", [False, True])
def test_a_deletion_lands_only_when_recorded_or_accepted(repo, recorded) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _own_edit(repo)
    (repo / SECOND).unlink()
    if recorded:
        hand_edit_record.record_deletion(record_dir(repo, RUN), SECOND)

    out = prod._land(repo)

    if not recorded:
        assert _at_head(repo, SECOND) == BASE and out["unlanded_paths"] == [SECOND], out
        _accept(repo, out["unlanded_remedy"])
        out = prod._land(repo)
    assert out["committed"] is True, out
    assert SECOND not in prod._git(["ls-tree", "-r", "--name-only", "HEAD"], repo).split()


def test_an_evicted_raw_image_is_no_proof(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import write_proof
    from coordinator_core.ops.dispatch_emit.refire_own_delta_union import Union, UnionEntry

    _two_files(repo)
    text = BASE.replace("line9", "PEER9")
    prod._write(repo, SECOND, text)
    entry = UnionEntry(SECOND, text.encode(), "0" * 40, "evicted", RUN)

    assert write_proof.unproven(repo, RUN, [SECOND], Union(paths={SECOND: entry})) == {SECOND}


def test_an_unreadable_manifest_of_an_inline_script_proves_nothing(repo) -> None:  # noqa: F811
    _two_files(repo)
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", "{torn")
    prod._author(repo, SECOND, BASE.replace("line9", "STRAY9"))
    prod._declare(repo, SECOND)

    out = prod._land(repo)

    assert "STRAY9" not in _at_head(repo, SECOND), out
    assert out["refused"] == REFUSED, out


def test_a_record_dir_that_lost_everything_but_the_falsifier_job_is_still_judged(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import falsifier_job, write_proof

    _two_files(repo)
    prod._write(repo, SECOND, BASE + "more\n")
    home = record_dir(repo, "lost")
    home.mkdir(parents=True)
    (home / falsifier_job.JOB_FILE).write_text("{}", encoding="utf-8")

    assert write_proof.unproven(repo, "lost", [SECOND]) == {SECOND}


# ---- the remedy


def test_the_remedy_lists_each_unrecorded_line_and_names_the_peer_that_claims_one(repo, monkeypatch) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND, "README.md")
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line9", "PEER9"))
    _peer_claims(repo, monkeypatch, "line9", "PEER9")
    prod._write(repo, "README.md", "seed\nstray\n")
    miss = {"path": "README.md", "tool": "Bash", "reason": "overlapping shell command of session S9"}
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/own-edit-misses.jsonl", json.dumps(miss) + "\n")

    out = prod._land(repo)
    text = out["unlanded_remedy"]

    assert "README.md (Bash overlapping shell command of session S9)" in text, text

    assert "+ README.md:2: stray" in text, text
    assert f"{SECOND}: claimed by {PEER}" in text, text
    assert _accept_call(text)["hand_edit_paths"] == ["README.md"], text


def test_an_accepted_file_a_peer_claims_a_line_of_stays_out(repo, monkeypatch) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line9", "PEER9"))
    hand_edit_record.record_hand_edits(
        repo, RUN, [SECOND], accept={SECOND: prod._git(["hash-object", SECOND], repo).strip()},
    )
    _peer_claims(repo, monkeypatch, "line9", "PEER9")

    out = prod._land(repo)

    assert "PEER9" not in _at_head(repo, SECOND), out


@pytest.mark.parametrize("caller_run", [RUN, "wf_other-run-id"])
def test_the_printed_acceptance_works_whatever_run_id_the_caller_passes(repo, caller_run) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, SECOND)
    prod._write(repo, SECOND, BASE.replace("line9", "STRAY9"))

    out = prod._land(repo, run_id=caller_run)
    assert out["refused"] == REFUSED, out
    _accept(repo, out["error"])
    again = prod._land(repo, run_id=caller_run)

    assert again["committed"] is True, again
    assert "STRAY9" in _at_head(repo, SECOND)


def test_the_printed_acceptance_lands_the_rest_after_a_partial_landing(repo) -> None:  # noqa: F811
    _two_files(repo)
    _stage(repo, OWN, SECOND)
    _own_edit(repo)
    prod._write(repo, SECOND, BASE.replace("line9", "STRAY9"))

    first = prod._land(repo)
    assert first["committed"] is True and first["unlanded_paths"] == [SECOND], first
    _accept(repo, first["unlanded_remedy"])
    second = prod._land(repo)

    assert second["committed"] is True, second
    assert "STRAY9" in _at_head(repo, SECOND) and "unlanded_paths" not in second


# ---- the frozen snapshot


@pytest.mark.parametrize("moved", [False, True])
def test_a_frozen_snapshot_needs_the_same_proof_or_its_printed_acceptance(repo, monkeypatch, moved) -> None:  # noqa: F811
    _two_files(repo)
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"halted": "commit"}))
    monkeypatch.setattr(land_remainder.writeset, "refuse_out_of_write_set", lambda *a: [])
    monkeypatch.setattr(land_remainder.verify, "verify_remainder", lambda *a, **k: {"retest": None})
    monkeypatch.setattr(land_remainder, "_landed_chunks", lambda *a: [])
    prod._write(repo, SECOND, BASE.replace("line9", "STRAY9"))
    sid = land_remainder_snapshot.freeze(repo, RUN, [SECOND])
    if moved:
        prod._write(repo, SECOND, BASE.replace("line9", "LATER9"))
    params = {"run_id": RUN, "snapshot_id": sid, "take_frozen": True}

    out = land_remainder.land(repo, params)
    assert out["refused"] == REFUSED and "STRAY9" in out["error"], out
    _accept(repo, out["error"])
    again = land_remainder.land(repo, params)

    assert again["landed"] is True, again
    assert "STRAY9" in _at_head(repo, SECOND)


@pytest.mark.parametrize("route", ["land_run", "terminal_commit"])
def test_a_note_that_fails_after_the_commit_never_costs_the_reply(repo, monkeypatch, caplog, route) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("note defect")

    if route == "land_run":
        _seed(repo)
        _own_edit(repo)
        _stage(repo, OWN)
        land = lambda: prod._land(repo)  # noqa: E731
    else:
        from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit as tc

        prod._write(repo, "a.py", "a\n")
        request = tc.CommitRequest(chunks=(tc.ChunkCommit(id="C1", title="t", paths=("a.py",)),))
        params = {"script_path": tc._write_script(repo, request), "incomplete_chunks": []}
        land = lambda: tc._call(repo, params)  # noqa: E731
    monkeypatch.setattr(hand_edit_record, "overlap_notes", broken)

    out = land()

    assert out["committed"] is True and out["sha"] in prod._git(["rev-list", "HEAD"], repo).split(), out
    assert "shell_overlaps" not in out
    assert "note shell_overlaps left out" in caplog.text
