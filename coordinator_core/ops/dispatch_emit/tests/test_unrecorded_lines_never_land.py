"""land_run never commits a line that no journaled edit, whole-file write by the run or withheld own blob accounts for."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_no_write_baseline_unproven as unbased
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests import test_land_run_registry_rows_own_only as registry
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_refire_union import (  # noqa: F401
    DECLARED,
    NOTES,
    _blob,
    _committed_versions,
    _gates,
    _shared_text,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

UNTOUCHED = "pkg/a.py"


def _commit_notes(root) -> str:
    prod._write(root, NOTES, _shared_text())
    prod._git(["add", NOTES], root)
    prod._git(["commit", "-q", "-m", "notes"], root)
    return prod._git(["rev-parse", f"HEAD:{NOTES}"], root).strip()


def _run_with_hand_line(root, *, snapshot: bool, later: bool, rewrite: bool = False) -> dict:
    """The run stages, a line is typed by hand, then the run edits line 8 of the same file. ``rewrite`` has the
    hand rewrite the run's own line 8 after the Edit instead."""
    base = _commit_notes(root)
    prod._author(root, DECLARED, "a = 1\n")
    prod._ask_script(root, DECLARED, NOTES)
    prod._record_dir(root)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    manifest = json.loads((root / record / "manifest.json").read_text(encoding="utf-8"))
    manifest["write_baseline"] = {NOTES: base}
    prod._write(root, f"{record}/manifest.json", json.dumps(manifest))
    if snapshot:
        stage_dirt_snapshot.write_snapshot(root, root / record)
    own_edit_journal.append(record_dir(root, RUN), NOTES, "edit", "line8", "OWN8")
    final = _shared_text({8: "HAND"} if rewrite else {3: "HAND", 8: "OWN8"})
    prod._author(root, NOTES, final)
    prod._write(root, f"{record}/write_prints.json", json.dumps({NOTES: _blob(root, final)}))
    blobs = {NOTES: _blob(root, final), DECLARED: _blob(root, "a = 1\n")}
    prod._write(root, f"{record}/measured-rev.json", json.dumps({"blobs": blobs, "removed": []}))
    if later:
        prod._write(root, NOTES, final + "LATER\n")
    return prod._land(root)


@pytest.mark.parametrize("later", [False, True], ids=["unchanged-after-measure", "changed-after-measure"])
@pytest.mark.parametrize("snapshot", [False, True], ids=["no-snapshot", "snapshot"])
def test_a_hand_line_in_a_baselined_path_the_run_edited_is_in_no_commit(repo, snapshot, later) -> None:
    out = _run_with_hand_line(repo, snapshot=snapshot, later=later)

    assert "HAND" not in _committed_versions(repo), out
    assert "LATER" not in _committed_versions(repo), out
    refusal = land_run.LANDING_TREE_DIFFERS if later else land_run.COMMIT_SET_NOT_RECORDED_HUNKS
    assert out["refused"] == refusal, out
    assert f"+ {NOTES}:3: 'HAND'" in out["error"], out


def test_a_hand_rewrite_of_an_edited_line_is_in_no_commit(repo) -> None:
    out = _run_with_hand_line(repo, snapshot=False, later=False, rewrite=True)

    assert "HAND" not in _committed_versions(repo), out
    assert out["refused"] == land_run.COMMIT_SET_NOT_RECORDED_HUNKS, out
    assert "'HAND'" in out["error"], out


def test_the_terminal_commit_never_supplies_a_measured_blob_holding_an_unjournaled_line(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import measured_rev
    from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit_no_write_baseline_own_edits as tc
    from coordinator_core.session import touch_record

    root = tc._build(tmp_path, monkeypatch)
    target = root / tc.BASED
    target.write_text("a = 1\nb = 3\nh = 9  # hand\n", encoding="utf-8", newline="\n")
    own_edit_journal.append(root / "state" / "warp" / tc.RUN, tc.BASED, "edit", "b = 2", "b = 3")
    touch_record.append_event(
        touch_record.sink_path(tc.session_dir_for(root / ".git", tc.SELF)), session_id=tc.SELF, agent_id=None,
        verb="T", path=tc.BASED, content_hash=touch_record.compute_content_hash(target), kind="w",
    )
    measured_rev.measured_rev(tc.RUN, [tc.BASED], root)
    target.write_text("a = 1\nb = 3\nh = 9  # hand\nc = 4  # peer\n", encoding="utf-8", newline="\n")

    out = tc._fire(root, tc.BASED)

    assert not out.get("measured_blob_landed"), out
    assert "# hand" not in tc._git(["log", "--all", "-p", "--", tc.BASED], root), out


def test_a_declared_path_with_no_baseline_the_run_never_wrote_is_left_out_and_named(repo) -> None:
    prod._write(repo, UNTOUCHED, "a = 1\n")
    prod._git(["add", UNTOUCHED], repo)
    prod._git(["commit", "-q", "-m", "a"], repo)
    prod._write(repo, UNTOUCHED, "a = 1\nHAND = 1\n")
    prod._author(repo, "pkg/new.py", "NEW = 1\n")
    prod._ask_script(repo, UNTOUCHED, "pkg/new.py")
    prod._record_dir(repo)

    out = prod._land(repo)

    assert "HAND" not in _committed_versions(repo, UNTOUCHED), out
    assert out["committed"] is True, out
    assert "pkg/new.py" in prod._tree(repo, out["sha"])
    assert out["withheld"][UNTOUCHED] == land_run.NO_RECORD_OF_A_WRITE, out


def test_a_path_the_em_withholds_is_named_withheld_and_never_offered_for_acceptance(repo) -> None:
    prod._write(repo, UNTOUCHED, "a = 1\n")
    prod._git(["add", UNTOUCHED], repo)
    prod._git(["commit", "-q", "-m", "a"], repo)
    prod._write(repo, UNTOUCHED, "a = 1\nHAND = 1\n")
    prod._author(repo, "pkg/new.py", "NEW = 1\n")
    prod._ask_script(repo, UNTOUCHED, "pkg/new.py")
    prod._record_dir(repo)

    out = prod._land(repo, withhold_paths=[{"path": UNTOUCHED, "reason": "typed by hand"}])

    assert out["committed"] is True, out
    assert "HAND" not in _committed_versions(repo, UNTOUCHED), out
    assert out["withheld"][UNTOUCHED] == "withheld", out
    assert "accept_blobs" not in json.dumps(out), out


def test_the_measured_blob_is_supplied_only_once_the_em_accepts_its_unjournaled_line(repo) -> None:
    from coordinator_core.ops.dispatch_emit import hand_edit_record, terminal_commit

    _commit_notes(repo)
    prod._author(repo, DECLARED, "a = 1\n")
    prod._ask_script(repo, DECLARED, NOTES)
    prod._record_dir(repo)
    own_edit_journal.append(record_dir(repo, RUN), NOTES, "edit", "line8", "OWN8")
    final = _shared_text({3: "HAND", 8: "OWN8"})
    prod._author(repo, NOTES, final)
    blobs = {NOTES: _blob(repo, final)}
    assert terminal_commit._beyond_journal(repo, RUN, [NOTES], blobs) == {NOTES}

    out = hand_edit_record.record_hand_edits(repo, RUN, [NOTES], accept=dict(blobs))

    assert "refused" not in out, out
    assert terminal_commit._beyond_journal(repo, RUN, [NOTES], blobs) == set()


def test_a_registry_surface_with_no_journal_passes_the_write_record_gate_and_a_plain_path_does_not(repo) -> None:
    from coordinator_core.authz.registration_quad_static import SURFACE_PATHS
    from coordinator_core.ops.dispatch_emit import write_proof

    surface = sorted(SURFACE_PATHS)[0]
    for path in (surface, UNTOUCHED):
        prod._write(repo, path, "x = 1\n")
    prod._record_dir(repo)

    out = write_proof.unproven(repo, RUN, [surface, UNTOUCHED])

    assert out == {UNTOUCHED}


def test_record_files_the_engine_writes_land_with_no_journal_line(repo):  # noqa: F811
    unbased._build(repo)
    records = prod._record_dir(repo)
    unbased._own_edit(repo, unbased.OTHER)

    out = unbased._land(repo, unbased.OTHER)

    assert out.get("committed") is True, out
    assert set(records) <= set(prod._git(["ls-tree", "-r", "--name-only", "HEAD"], repo).split()), out


def test_a_registry_surface_file_lands_with_no_journal_line(repo):  # noqa: F811
    registry._seed_registry(repo)
    unbased._build(repo)
    own = registry._with_rows('    "again.op": "coordinator_core.ops.base_mod",\n')
    prod._author(repo, registry.REGISTRY_MAP, own)

    out = unbased._land(repo, registry.REGISTRY_MAP)

    assert out.get("committed") is True, out
    assert unbased._head(repo, registry.REGISTRY_MAP) == own
