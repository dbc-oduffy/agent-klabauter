"""A path a stage adopted (an ``adopts_stranded`` row, a session's own dirt) lands the bytes the stage recorded plus
the run's journaled edits since. A line typed after the adoption is in no commit."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, co_tenant_owner, hand_edit_record, land_run, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, ManifestRow, record_dir
from coordinator_core.ops.dispatch_emit.refire_own_delta_union import own_delta_union
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_refire_union import (  # noqa: F401
    NOTES,
    _accept,
    _accept_call,
    _committed_versions,
    _gates,
    _shared_text,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

STRANDED = {3: "STRANDED"}
PEER = "ask-20261210T000001-bbbbbb"
LATER_RUN = "ask-20991231T000000-abcdef"


def _seed(root) -> None:
    prod._write(root, NOTES, _shared_text())
    prod._git(["add", NOTES], root)
    prod._git(["commit", "-q", "-m", "notes"], root)


def _script(root) -> None:
    """The run's landing script, over a manifest whose one row declares the path."""
    prod._ask_script(root, NOTES)
    path = f"{RECORD_DIR_ROOT}/{RUN}/manifest.json"
    doc = json.loads((root / path).read_text(encoding="utf-8"))
    row = ManifestRow(
        id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md", writes=(NOTES,), wave=0,
        adopts_stranded=True,
    )
    prod._write(root, path, json.dumps({**doc, "rows": [row.to_json()]}))


def _adopt(root, text: str | None = None) -> None:
    """HEAD holds the seed, the tree the stranded lines; the run's first stage adopts them."""
    _seed(root)
    prod._write(root, NOTES, text if text is not None else _shared_text(STRANDED))
    prod._record_dir(root)
    hand_edit_record.record_adopted(root, RUN, [NOTES])
    _script(root)


def _journal(root, old: str, new: str, run: str = RUN) -> None:
    path = root / NOTES
    prod._write(root, NOTES, path.read_text(encoding="utf-8").replace(old, new))
    own_edit_journal.append(record_dir(root, run), NOTES, "edit", old, new)


def _head(root) -> str:
    return prod._git(["show", f"HEAD:{NOTES}"], root)


def test_adopted_lines_land_with_no_journal_line(repo) -> None:
    _adopt(repo)

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == _shared_text(STRANDED)
    assert "unlanded_paths" not in out, out


def test_adopted_lines_and_the_runs_later_edits_land(repo) -> None:
    _adopt(repo)
    _journal(repo, "line8", "OWN8")
    _journal(repo, "STRANDED", "STRANDED reworded")

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == _shared_text({3: "STRANDED reworded", 8: "OWN8"})


@pytest.mark.parametrize("edited", [False, True], ids=["adopted-only", "with-own-edit"])
def test_a_line_typed_after_the_adoption_is_in_no_commit_and_stays_dirty(repo, edited) -> None:
    _adopt(repo)
    if edited:
        _journal(repo, "line8", "OWN8")
    typed = (repo / NOTES).read_text(encoding="utf-8").replace("line6", "TYPED")
    prod._write(repo, NOTES, typed)

    out = prod._land(repo)

    assert "TYPED" not in _committed_versions(repo), out
    assert (repo / NOTES).read_text(encoding="utf-8") == typed
    assert f"+ {NOTES}:6: 'TYPED'" in out.get("unlanded_lines", out["error"]), out


def test_an_adopted_line_a_peer_claims_is_in_no_commit(repo, monkeypatch) -> None:
    _adopt(repo)
    own_edit_journal.append(record_dir(repo, PEER), NOTES, "edit", "line3", "STRANDED")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (PEER,))

    out = prod._land(repo)

    assert "STRANDED" not in _committed_versions(repo), out


def test_a_change_at_head_since_the_adoption_is_kept(repo) -> None:
    _adopt(repo)
    adopted = _shared_text({3: "STRANDED", 8: "MERGED"})
    prod._write(repo, NOTES, _shared_text({8: "MERGED"}))
    prod._git(["commit", "-q", "-m", "peer", "--", NOTES], repo)
    prod._write(repo, NOTES, adopted)

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == adopted


def test_a_second_stage_of_the_run_keeps_the_first_record(repo) -> None:
    _adopt(repo)
    first = hand_edit_record.adopted_blobs(repo, RUN)
    prod._write(repo, NOTES, _shared_text({3: "STRANDED", 6: "TYPED"}))

    hand_edit_record.record_adopted(repo, RUN, [NOTES])

    assert hand_edit_record.adopted_blobs(repo, RUN) == first


def _refire(root) -> None:
    prod._write(root, f"state/warp/{LATER_RUN}/run.json", json.dumps({"run_id": LATER_RUN, "resumed_from": RUN}))
    hand_edit_record.record_adopted(root, LATER_RUN, [NOTES])


def test_a_refire_under_a_new_run_id_carries_the_first_record_and_the_chains_journal(repo) -> None:
    _adopt(repo)
    _journal(repo, "line8", "OWN8")
    prod._write(repo, NOTES, _shared_text({3: "STRANDED", 6: "TYPED", 8: "OWN8"}))

    _refire(repo)
    _journal(repo, "line9", "OWN9", LATER_RUN)

    assert hand_edit_record.adopted_blobs(repo, LATER_RUN) == hand_edit_record.adopted_blobs(repo, RUN)
    assert own_delta_union(repo, LATER_RUN).paths[NOTES].image.decode() == _shared_text(
        {3: "STRANDED", 8: "OWN8", 9: "OWN9"}
    )


def test_a_refire_of_a_run_staged_with_no_record_records_nothing(repo) -> None:
    _seed(repo)
    prod._write(repo, NOTES, _shared_text(STRANDED))
    prod._write(
        repo, f"state/warp/{RUN}/manifest.json", json.dumps({"rows": [{"id": "C1", "writes": [NOTES]}]}),
    )

    _refire(repo)

    assert hand_edit_record.adopted_blobs(repo, LATER_RUN) == {}


def _unrecorded(root) -> dict:
    """A run staged before adoption was recorded: the stranded lines are in the tree, no record holds them."""
    _seed(root)
    prod._write(root, NOTES, _shared_text(STRANDED))
    prod._record_dir(root)
    _script(root)
    return prod._land(root)


def test_with_no_adopted_record_the_landing_refuses_and_the_printed_call_lands_exactly_those_bytes(repo) -> None:
    out = _unrecorded(repo)
    assert out["refused"] == land_run.NO_RECORD_OF_A_WRITE, out
    assert "STRANDED" not in _committed_versions(repo)
    call = _accept_call(out["error"])

    assert "refused" not in _accept(repo, call)
    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == _shared_text(STRANDED)


def test_the_printed_call_refuses_once_the_bytes_changed(repo) -> None:
    call = _accept_call(_unrecorded(repo)["error"])
    prod._write(repo, NOTES, _shared_text({3: "STRANDED", 6: "TYPED"}))

    assert "changed since" in json.dumps(_accept(repo, call))
    assert "TYPED" not in _committed_versions(repo)


def test_accepted_bytes_changed_after_the_acceptance_refuse_again(repo) -> None:
    _accept(repo, _accept_call(_unrecorded(repo)["error"]))
    prod._write(repo, NOTES, _shared_text({3: "STRANDED", 6: "TYPED"}))

    out = prod._land(repo)

    assert out.get("committed") is not True, out
    assert "TYPED" not in _committed_versions(repo)


def test_a_shell_edit_of_an_adopted_path_is_listed_and_lands_once_accepted(repo) -> None:
    _adopt(repo)
    prod._write(repo, NOTES, _shared_text({3: "STRANDED", 6: "formatted"}))

    out = prod._land(repo)
    assert "formatted" not in _committed_versions(repo), out
    assert "A shell edit is recorded only when no other writer can have made it." in out["unlanded_lines"], out
    assert "refused" not in _accept(repo, _accept_call(out["unlanded_lines"]))
    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == _shared_text({3: "STRANDED", 6: "formatted"})


@pytest.mark.parametrize("recorded", [False, True])
def test_a_deleted_adopted_path_lands_its_deletion_once_recorded_or_accepted(repo, recorded) -> None:
    _adopt(repo)
    (repo / NOTES).unlink()
    if recorded:
        hand_edit_record.record_deletion(record_dir(repo, RUN), NOTES)

    out = prod._land(repo)
    if not recorded:
        assert out["refused"] == "no-record-of-a-run-write" and _head(repo) == _shared_text(), out
        assert "refused" not in _accept(repo, _accept_call(out["error"]))
        out = prod._land(repo)

    assert out["committed"] is True, out
    assert NOTES not in prod._git(["ls-tree", "-r", "--name-only", "HEAD"], repo).split()


@pytest.mark.parametrize("journaled", [False, True])
def test_a_path_absent_at_the_adoption_is_recorded_as_absent(repo, journaled) -> None:
    prod._record_dir(repo)
    hand_edit_record.record_adopted(repo, RUN, [NOTES])
    _script(repo)
    prod._write(repo, NOTES, "NEW\n")
    if journaled:
        own_edit_journal.append(record_dir(repo, RUN), NOTES, "write", "", "NEW\n")

    out = prod._land(repo)

    assert hand_edit_record.adopted_blobs(repo, RUN)[NOTES]["blob"] is None
    assert (out.get("committed") is True) is journaled, out
    assert ("NEW" in _committed_versions(repo)) is journaled


def test_a_crlf_checkout_of_adopted_lines_lands_as_lf(repo) -> None:
    prod._git(["config", "core.autocrlf", "true"], repo)
    _seed(repo)
    (repo / NOTES).write_bytes(_shared_text(STRANDED).replace("\n", "\r\n").encode())
    prod._record_dir(repo)
    hand_edit_record.record_adopted(repo, RUN, [NOTES])
    _script(repo)

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert _head(repo) == _shared_text(STRANDED)
    assert "unlanded_paths" not in out, out


def test_the_stage_records_the_paths_of_an_adopting_row_only(repo) -> None:
    from types import SimpleNamespace

    rows = [SimpleNamespace(writes=[NOTES], adopts_stranded=True), SimpleNamespace(writes=["pkg/b.py"], adopts_stranded=False)]

    assert ask_stage._file_writes(repo, [r for r in rows if r.adopts_stranded]) == [NOTES]
    assert ask_stage._baselined_write_paths(repo, rows) == ["pkg/b.py"]
