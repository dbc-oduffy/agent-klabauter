"""Witness shapes (7c3ffe, 4c2585, c0c20f refire, 92ba29) through the halted terminal_commit path: the recorded own delta holds every hunk the run wrote."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    _blob,
    _put,
)
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import LEDGER, _git, repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261211T100000-7c3ffe"
SIZING = "state/sizings/2026-12/2026-12-11-measured-rev-own-blobs-projection-c0c20f.yaml"


def _stage(root: Path, run_id: str, heads: dict, trees: dict, *, sizing: str | None = None) -> Path:
    """Commit ``heads``, dirty the tree with ``trees`` (None bytes = file absent at HEAD is not committed), and
    write a halt marker withholding every path plus a manifest whose run base is the commit."""
    for rel, data in heads.items():
        _put(root, rel, data)
    if heads:
        _git(["add", "."], root)
        _git(["commit", "-q", "-m", "witness head"], root)
    base = _git(["rev-parse", "HEAD"], root).strip()
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    run_json = {"run_id": run_id, **({"sizing_rel": sizing} if sizing else {})}
    (rdir / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
    for rel, data in trees.items():
        _put(root, rel, data)
    (rdir / "manifest.json").write_text(json.dumps({"rows": [], "write_baseline": {}}), encoding="utf-8")
    withheld = {rel: "halt-record-only" for rel in trees}
    (rdir / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "ledger-check", "run_base_sha": base, "run_artifacts": {"withheld": withheld},
    }), encoding="utf-8")
    return rdir


def _land(root: Path, run_id: str) -> dict:
    """The halted landing may refuse a code write absent from the halt commit's tree; the own-delta record is written regardless."""
    return terminal_commit._handler({"run_id": run_id, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def _recorded(root: Path, run_id: str) -> dict:
    return json.loads((record_dir(root, run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))


def test_7c3ffe_an_unjournaled_import_hunk_rides_with_the_journaled_body_hunk(repo) -> None:
    rel = "coordinator_core/ops/dispatch_test_leg.py"
    head = b"import json\n\n\ndef leg():\n    return None\n"
    tree = b"import json\nimport sys\nimport tempfile\n\n\ndef leg():\n    return tempfile.gettempdir(), sys.argv\n"
    rdir = _stage(repo, RUN, {rel: head}, {rel: tree})
    own_edit_journal.append(rdir, rel, "edit", "    return None", "    return tempfile.gettempdir(), sys.argv")

    _land(repo, RUN)

    doc = _recorded(repo, RUN)
    image = _blob(repo, doc["paths"][rel]["blob"])
    assert b"import tempfile" in image and b"import sys" in image
    assert b"return tempfile.gettempdir(), sys.argv" in image
    assert rel not in doc.get("excluded", {}) and rel not in doc.get("unlandable", [])


def test_4c2585_all_seventeen_declared_writes_record_and_the_mirror_keeps_its_main_hunk(repo) -> None:
    files = [f"coordinator_core/declared_{i:02d}.py" for i in range(17)]
    mirror = files[0]
    heads = {rel: b"seed\n" for rel in files}
    heads[mirror] = b"def register():\n    return old_registry()\n\n\nTAIL = 1\n"
    trees = {rel: b"import os\nseed\nbody\n" for rel in files}
    trees[mirror] = b"def register():\n    return ml_replace_registry()\n\n\nTAIL = 2\n"
    rdir = _stage(repo, "ask-20261211T100001-4c2585", heads, trees)
    rdir_run = "ask-20261211T100001-4c2585"
    for rel in files[1:7]:
        own_edit_journal.append(rdir, rel, "edit", "seed", "seed\nbody")
    own_edit_journal.append(rdir, mirror, "edit", "TAIL = 1", "TAIL = 2")

    _land(repo, rdir_run)

    doc = _recorded(repo, rdir_run)
    assert set(files) <= set(doc["paths"]), sorted(set(files) - set(doc["paths"]))
    assert not set(files) & set(doc.get("excluded", {}))
    image = _blob(repo, doc["paths"][mirror]["blob"])
    assert b"ml_replace_registry()" in image and b"old_registry()" not in image
    assert b"TAIL = 2" in image


def test_c0c20f_a_refire_under_a_new_run_id_records_the_earlier_attempts_journaled_paths(repo) -> None:
    ask = "ask-20261211T161435-c0c20f"
    refire = "warp-2026-12-11-measured-rev-own-blobs-projection-c0c20f-20261211T173614-d32a94"
    a, b = "pkg/projection.py", "pkg/measured.py"
    heads = {a: b"a = 1\n", b: b"b = 1\n"}
    ask_dir = record_dir(repo, ask)
    ask_dir.mkdir(parents=True, exist_ok=True)
    (ask_dir / "run.json").write_text(json.dumps({"run_id": ask, "sizing_rel": SIZING}), encoding="utf-8")
    _stage(repo, refire, heads, {a: b"a = 2\n", b: b"b = 2\n"}, sizing=SIZING)
    own_edit_journal.append(ask_dir, a, "edit", "a = 1", "a = 2")
    own_edit_journal.append(ask_dir, b, "edit", "b = 1", "b = 2")
    assert own_edit_journal.entries(record_dir(repo, refire)) != {}

    _land(repo, refire)

    doc = _recorded(repo, refire)
    assert set(doc["paths"]) == {a, b}
    assert _blob(repo, doc["paths"][a]["blob"]) == b"a = 2\n"
    assert _blob(repo, doc["paths"][b]["blob"]) == b"b = 2\n"


def test_92ba29_an_untracked_new_module_and_the_runs_hunks_in_peer_cohosted_files_record_minus_peer_spans(
    repo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "ask-20261211T142301-92ba29"
    peer_run = "ask-20261211T142301-eeeeee"
    new_module = "coordinator_core/ops/spine_dump.py"
    cohosted = ["coordinator_core/execute_plan_assemble/close_out_and_stamp.py", "coordinator_core/ops/plan_signoff.py"]
    own_text = "from coordinator_core.ops.spine_dump import _dump_rows, _splice_body"
    heads = {rel: b"import os\n\n\ndef write():\n    return 1\n" for rel in cohosted}
    trees = {
        rel: b"import os\nPEER_HUNK = 1\n\n\ndef write():\n    return 1\n\n" + own_text.encode() + b"\n" for rel in cohosted
    }
    trees[new_module] = b"def _dump_rows():\n    return []\n\n\ndef _splice_body():\n    return ''\n"
    rdir = _stage(repo, run_id, heads, trees)
    for rel in cohosted:
        own_edit_journal.append(rdir, rel, "edit", "    return 1\n", f"    return 1\n\n{own_text}\n")
    peer_dir = record_dir(repo, peer_run)
    peer_dir.mkdir(parents=True, exist_ok=True)
    for rel in cohosted:
        own_edit_journal.append(peer_dir, rel, "edit", "def write", "PEER_HUNK = 1\n")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda r, path, *, exclude_run_id: (peer_run,))
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})

    _land(repo, run_id)

    doc = _recorded(repo, run_id)
    assert new_module in doc["paths"], doc
    assert b"def _dump_rows" in _blob(repo, doc["paths"][new_module]["blob"])
    for rel in cohosted:
        assert rel in doc["paths"], doc
        image = _blob(repo, doc["paths"][rel]["blob"])
        assert own_text.encode() in image
        assert b"PEER_HUNK" not in image
