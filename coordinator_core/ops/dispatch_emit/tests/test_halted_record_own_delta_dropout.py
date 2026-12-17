"""Own-delta recorder dropout, and the `recorded_overlay_blobs` reader.

Diagnosis of the witnessed dropout (a run's `.gitattributes` and a binary `.npz` absent from
`withheld-own-delta.json`). Reproduced and fixed: cause (b) of the plan Problem, a wanted path whose own-delta
image equals HEAD bytes was named in neither `paths` nor `unlandable` (it now lands under `unchanged`). Not
reproduced: cause (c), a binary new file and `.gitattributes` record their exact bytes; and cause (a), the
production halt path withholds claimed product paths before the recorder runs, so they are candidates
(they appear under `excluded` when no attribution names them). The witness run's own records are not on this
box, so which of these dropped its paths is not provable here; the recorder now names every wanted path.
"""

from __future__ import annotations

import json

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object, write_object
from coordinator_core.ops.dispatch_emit import halt_refire, halted_record_commit, hunk_provenance
from coordinator_core.ops.dispatch_emit.ask_contract import (
    MEASURED_REV_RECORD,
    RECORD_DIR_ROOT,
    measured_rev_record_path,
)
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _write_record,
    repo,
)
from coordinator_core.session import scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"
ATTR = ".gitattributes"
NPZ = "data/x.npz"
RECORD = f"{RECORD_DIR_ROOT}/{RUN}"
BINARY = bytes(range(256)) + b"\r\n\x00PK\x03\x04" + bytes(range(255, 0, -1))
ATTR_BYTES = b"*.npz binary\n"


def _recorded(root) -> dict:
    return json.loads((root / RECORD / halt_refire.WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))


def _blob(root, sha: str) -> bytes:
    kind, data = read_object(resolve_git_common_dir(root), sha)
    assert kind == "blob"
    return data


def _named(doc: dict) -> set:
    return set(doc.get("paths", {})) | set(doc.get("unlandable", [])) | set(doc.get("excluded", {})) | set(
        doc.get("unchanged", [])
    )


def test_late_product_gitattributes_and_binary_are_recorded_not_dropped(repo, monkeypatch) -> None:
    _write_record(repo, RUN)
    (repo / ATTR).write_bytes(ATTR_BYTES)
    (repo / NPZ).parent.mkdir()
    (repo / NPZ).write_bytes(BINARY)
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: [ATTR, NPZ])

    out = _call(repo, session_id=SESSION, doc_paths=[ATTR, NPZ])

    assert out["committed"] is True, out
    assert {ATTR, NPZ} <= set(out["withheld"]), out["withheld"]
    doc = _recorded(repo)
    assert {ATTR, NPZ} <= _named(doc), doc


def test_an_attributed_binary_and_gitattributes_record_their_exact_bytes(repo) -> None:
    _write_record(repo, RUN)
    (repo / ATTR).write_bytes(ATTR_BYTES)
    (repo / NPZ).parent.mkdir()
    (repo / NPZ).write_bytes(BINARY)
    withheld = {ATTR: halted_record_commit.HALT_PRODUCT_REASON, NPZ: halted_record_commit.HALT_PRODUCT_REASON}

    halted_record_commit._record_withheld_own_delta(repo, RECORD, withheld, [], RUN, own=[ATTR, NPZ])

    doc = _recorded(repo)
    assert _blob(repo, doc["paths"][NPZ]["blob"]) == BINARY
    assert _blob(repo, doc["paths"][ATTR]["blob"]) == ATTR_BYTES


def test_a_wanted_path_equal_to_head_is_named_unchanged_not_dropped(repo) -> None:
    (repo / ATTR).write_bytes(ATTR_BYTES)
    _git(["add", ATTR], repo)
    _git(["commit", "-q", "-m", "attr"], repo)
    _write_record(repo, RUN)
    older = write_object(resolve_git_common_dir(repo), b"blob", b"*.npz text\n")
    (repo / RECORD / "manifest.json").write_text(
        json.dumps({"rows": [], "write_baseline": {ATTR: older}}), encoding="utf-8",
    )
    paths: list = []

    halted_record_commit._record_withheld_own_delta(
        repo, RECORD, {ATTR: halted_record_commit.HALT_PRODUCT_REASON}, paths, RUN, own=[ATTR],
    )

    doc = _recorded(repo)
    assert doc["unchanged"] == [ATTR], doc
    assert ATTR not in doc.get("paths", {})


def _seed_overlay(root, *, blobs: dict, peer_hunks=None, overlay=None, removed=()) -> None:
    rec = measured_rev_record_path(root, RUN)
    rec.parent.mkdir(parents=True, exist_ok=True)
    doc = {"blobs": blobs, "removed": list(removed)}
    if peer_hunks:
        doc["peer_hunks"] = peer_hunks
    if overlay:
        doc["overlay_sha"] = overlay
    rec.write_text(json.dumps(doc), encoding="utf-8")


def test_the_overlay_reader_names_plain_paths_posix_and_skips_removed(repo) -> None:
    _seed_overlay(repo, blobs={ATTR: "a" * 40, "data\\x.npz": "b" * 40, "gone.txt": "c" * 40}, removed=["gone.txt"])

    assert hunk_provenance.recorded_overlay_blobs(repo, RUN) == {ATTR: "a" * 40, NPZ: "b" * 40}
    assert MEASURED_REV_RECORD in str(measured_rev_record_path(repo, RUN))


def test_the_overlay_reader_resolves_a_peer_hunks_path_from_the_overlay_tree_never_blobs(repo) -> None:
    common = resolve_git_common_dir(repo)
    own = write_object(common, b"blob", b"own only\n")
    whole = write_object(common, b"blob", b"own only\npeer hunk\n")
    tree = write_object(common, b"tree", b"100644 shared.txt\x00" + bytes.fromhex(own))
    overlay = write_object(common, b"commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
    _seed_overlay(
        repo,
        blobs={"shared.txt": whole, ATTR: "a" * 40},
        peer_hunks={"shared.txt": {"owner": "peer", "lines": [2], "split": True}},
        overlay=overlay,
    )

    got = hunk_provenance.recorded_overlay_blobs(repo, RUN)

    assert got["shared.txt"] == own != whole
    assert got[ATTR] == "a" * 40


def test_a_peer_hunks_path_without_a_readable_overlay_entry_is_omitted(repo) -> None:
    _seed_overlay(
        repo,
        blobs={"shared.txt": "d" * 40, ATTR: "a" * 40},
        peer_hunks={"shared.txt": {"owner": "peer", "lines": [2], "split": False}},
    )

    assert hunk_provenance.recorded_overlay_blobs(repo, RUN) == {ATTR: "a" * 40}


def test_the_overlay_reader_returns_empty_for_an_absent_or_unreadable_record(repo) -> None:
    assert hunk_provenance.recorded_overlay_blobs(repo, RUN) == {}
    rec = measured_rev_record_path(repo, RUN)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text("{not json", encoding="utf-8")
    assert hunk_provenance.recorded_overlay_blobs(repo, RUN) == {}
    assert hunk_provenance.recorded_overlay_blobs(repo, "../bad") == {}
