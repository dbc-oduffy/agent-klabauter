"""dispatch.land_run: a changed file the run neither declared nor journaled stays out and is named, and the rest of the
run lands. A file created in a declared folder since the stage lands while no other run or session holds it."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import hand_edit_record, land_run, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_refire_union import _gates  # noqa: F401
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN = "pkg/own.py"
FOREIGN = "pkg/live_runs.py"
FOLDER = "pkg/made"
REPORT = "reports/C1.md"
PEER = "ask-20261221T000000-9723ea"
OTHER = "5e1f0000-0000-4000-8000-0000000000b2"


def _seed(root) -> None:
    for rel, text in {
        "pkg/__init__.py": "", f"{FOLDER}/__init__.py": "", OWN: "a = 1\n", FOREIGN: "def rows():\n    return []\n",
    }.items():
        prod._write(root, rel, text)
    prod._git(["add", "pkg"], root)
    prod._git(["commit", "-q", "-m", "pkg"], root)
    prod._record_dir(root)


def _stage(root, *paths: str, folder: str = "") -> None:
    if folder:
        hand_edit_record.record_folders(root, RUN, [folder])
    marker = f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt"
    prefixes = (folder,) if folder else ()
    chunk = ChunkCommit(id="C1", title="t1", paths=paths, prefixes=prefixes, report=REPORT)
    prod._write(root, marker, render_marker(CommitRequest(chunks=(chunk,), plan_path=prod.PLAN)) + "\n")
    row = ManifestRow(
        id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md", writes=paths,
        writes_under=prefixes, wave=0,
    )
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(row,), review_declared_paths=(), marker_path=marker,
    )
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    prod._write(root, prod.SCRIPT, f"{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{RUN}/manifest.json\n")


def _own_edit(root, new: str = "a = 2\n") -> None:
    prod._author(root, OWN, new)
    own_edit_journal.append(record_dir(root, RUN), OWN, "edit", "a = 1\n", new)


def _measured(root, *paths: str) -> None:
    blobs = {p: prod._git(["hash-object", p], root).strip() for p in paths}
    doc = {"paths": list(paths), "blobs": blobs, "removed": []}
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/measured-rev.json", json.dumps(doc))


@pytest.mark.parametrize("owner", ["halted", "unknown"])
@pytest.mark.parametrize("route", ["measured", "imported"])
def test_a_changed_file_the_run_neither_declared_nor_journaled_stays_out(repo, owner, route) -> None:
    """Commit b0b616ff75: run c011c5 landed run 9723ea's lines of an undeclared module."""
    _seed(repo)
    foreign = "def rows():\n    return []\n\n\ndef named():\n    return 1\n"
    prod._write(repo, FOREIGN, foreign)
    if owner == "halted":
        own_edit_journal.append(record_dir(repo, PEER), FOREIGN, "edit", "    return []\n", foreign.partition("\n")[2])
        prod._write(repo, f"{RECORD_DIR_ROOT}/{PEER}/halted.json", json.dumps({"status": "halted", "run_id": PEER}))
    user = "from pkg.live_runs import named\n\nX = named()\n"
    if route == "imported":
        _stage(repo, OWN, "pkg/user.py")
        prod._author(repo, "pkg/user.py", user)
        own_edit_journal.append(record_dir(repo, RUN), "pkg/user.py", "write", "", user)
    else:
        _stage(repo, OWN)
    _own_edit(repo)
    if route == "measured":
        _measured(repo, OWN, FOREIGN)

    out = prod._land(repo)

    assert "named" not in prod._git(["show", f"HEAD:{FOREIGN}"], repo), out
    assert (repo / FOREIGN).read_text(encoding="utf-8") == foreign
    assert FOREIGN in json.dumps(out), out
    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{OWN}"], repo) == "a = 2\n"


def test_record_files_and_an_undeclared_file_the_run_journaled_still_land(repo) -> None:
    _seed(repo)
    _stage(repo, OWN)
    _own_edit(repo)
    new = "def rows():\n    return [1]\n"
    prod._write(repo, FOREIGN, new)
    own_edit_journal.append(record_dir(repo, RUN), FOREIGN, "edit", "return []", "return [1]")

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{FOREIGN}"], repo) == new
    assert "unlanded_paths" not in out, out


@pytest.mark.parametrize("listed", [False, True], ids=["folder-only", "report-lists-it"])
def test_a_file_a_script_creates_in_a_declared_folder_lands_and_is_named(repo, listed) -> None:
    _seed(repo)
    _stage(repo, OWN, folder=FOLDER)
    _own_edit(repo)
    prod._write(repo, f"{FOLDER}/gen.py", "G = 1\n")
    prod._write(repo, REPORT, f"DONE\ncreated-under-prefix: {FOLDER}/gen.py\n" if listed else "DONE\n")

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert f"{FOLDER}/gen.py" in prod._tree(repo, out["sha"])
    assert out["created_in_folder"] == [f"{FOLDER}/gen.py"], out


def _peer_session_writes(root, rel: str) -> None:
    prod._write(root, rel, "P = 1\n")
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", OTHER)), session_id=OTHER, agent_id=None, verb="T",
        path=rel, content_hash=touch_record.compute_content_hash(root / rel), kind="w",
    )


@pytest.mark.parametrize("other", ["session", "before-stage", "tracked"])
def test_any_other_file_in_the_folder_stays_out_with_its_reason_and_the_rest_lands(repo, other) -> None:
    _seed(repo)
    rel = f"{FOLDER}/{'__init__' if other == 'tracked' else 'theirs'}.py"
    if other == "before-stage":
        prod._write(repo, rel, "P = 1\n")
    _stage(repo, OWN, folder=FOLDER)
    _own_edit(repo)
    if other == "session":
        _peer_session_writes(repo, rel)
    elif other == "tracked":
        prod._write(repo, rel, "P = 1\n")
    prod._write(repo, f"{FOLDER}/gen.py", "G = 1\n")
    prod._write(repo, REPORT, f"DONE\ncreated-under-prefix: {rel}\n")

    out = prod._land(repo)

    assert out["committed"] is True, out
    landed = prod._git(["diff-tree", "-r", "--name-only", "--no-commit-id", out["sha"]], repo).split()
    assert {OWN, f"{FOLDER}/gen.py"} <= set(landed)
    assert rel not in landed
    assert out["withheld"][rel] == land_run.NO_RECORD_OF_A_WRITE, out
    assert rel in out["unlanded_paths"] and "dispatch.restore_evicted" in out["unlanded_remedy"], out


def test_a_request_naming_only_the_folder_refuses_with_a_name_and_a_reason_when_nothing_is_proven(repo) -> None:
    _seed(repo)
    _stage(repo, folder=FOLDER)
    _peer_session_writes(repo, f"{FOLDER}/theirs.py")
    prod._write(repo, REPORT, "DONE\n")

    out = prod._land(repo)

    assert out.get("committed") is not True, out
    assert out["refused"] == land_run.NO_RECORD_OF_A_WRITE, out
    assert f"{FOLDER}/theirs.py" in out["error"], out


def test_a_later_stage_keeps_the_first_folder_listing(repo) -> None:
    _seed(repo)
    _stage(repo, folder=FOLDER)
    prod._write(repo, f"{FOLDER}/gen.py", "G = 1\n")

    hand_edit_record.record_folders(repo, RUN, [FOLDER])

    assert hand_edit_record.new_in_folders(repo, RUN) == [f"{FOLDER}/gen.py"]


def test_the_refusal_names_a_shell_edit_the_journal_reports_as_missed(repo) -> None:
    _seed(repo)
    _stage(repo, OWN)
    prod._write(repo, OWN, "a = 3\n")
    miss = {"path": str(repo / OWN), "tool": "Bash", "reason": "sed -i"}
    prod._write(repo, f"{RECORD_DIR_ROOT}/{RUN}/{hand_edit_record.MISSES_FILE}", json.dumps(miss) + "\n")

    out = prod._land(repo)

    assert out["refused"] == land_run.NO_RECORD_OF_A_WRITE, out
    assert hand_edit_record.MISSES_FILE in out["error"] and OWN in out["error"], out
