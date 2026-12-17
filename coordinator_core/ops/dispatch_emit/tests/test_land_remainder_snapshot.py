"""Frozen-snapshot record: id, freeze from paths and from a blob map, load, divergence, reattribution."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.commit import CommitRefused
from coordinator_core.ops.dispatch_emit import land_remainder_snapshot as snap
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

RUN = "warp-snap-run"
OTHER = "warp-other-run"


def _git(args, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "a").mkdir()
    (root / "a" / "one.py").write_bytes(b"ONE = 1\n")
    (root / "a" / "two.py").write_bytes(b"TWO = 2\n")
    return root


def test_id_is_sha256_of_sorted_normalised_lines_and_order_free():
    blobs = {"b/two.py": "2" * 40, "a/one.py": "1" * 40}
    want = hashlib.sha256(f"a/one.py\t{'1' * 40}\nb/two.py\t{'2' * 40}\n".encode()).hexdigest()
    assert snap.snapshot_id_of(blobs) == want
    assert snap.snapshot_id_of({"b\\two.py": "2" * 40, "a/one.py": "1" * 40}) == want
    assert snap.snapshot_id_of({"a/one.py": "1" * 41}) != snap.snapshot_id_of({"a/one.py": "1" * 40})


def test_freeze_from_paths_records_blobs_and_writes_objects(repo):
    sid = snap.freeze(repo, RUN, ["a/one.py", "a\\two.py"])
    assert len(sid) == 64 and int(sid, 16) >= 0
    path = repo / "state" / "warp" / RUN / "frozen-snapshots" / f"{sid}.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["blobs"] == {"a/one.py": _sha(b"ONE = 1\n"), "a/two.py": _sha(b"TWO = 2\n")}
    assert rec["snapshot_id"] == sid and rec["run_id"] == RUN and rec["reattributed_from"] == []
    assert rec["frozen_at"] and rec["id_scheme"] == "sha256"
    assert sid == snap.snapshot_id_of(rec["blobs"])
    assert _git(["cat-file", "-p", rec["blobs"]["a/one.py"]], repo) == "ONE = 1"


def test_load_round_trips_and_unknown_or_unsafe_is_none(repo):
    sid = snap.freeze(repo, RUN, ["a/one.py"])
    assert snap.load(repo, RUN, sid)["blobs"] == {"a/one.py": _sha(b"ONE = 1\n")}
    assert snap.load(repo, RUN, "0" * 64) is None
    assert snap.load(repo, OTHER, sid) is None
    assert snap.load(repo, RUN, "../x") is None
    with pytest.raises(ValueError):
        snap.record_path(repo, RUN, "../x")


def test_freeze_from_blob_map_keeps_a_caller_id_as_given(repo):
    blobs = {"a/one.py": "1" * 40}
    sid = snap.freeze(repo, RUN, blobs, snapshot_id="aaf49bc1" + "0" * 56)
    assert sid == "aaf49bc1" + "0" * 56
    rec = snap.load(repo, RUN, sid)
    assert rec["id_scheme"] == "external" and rec["blobs"] == blobs
    computed = snap.freeze(repo, RUN, blobs)
    assert computed == snap.snapshot_id_of(blobs) != sid
    assert snap.load(repo, RUN, computed)["id_scheme"] == "sha256"


def test_freeze_refuses_an_empty_set_and_a_missing_path(repo):
    with pytest.raises(ValueError):
        snap.freeze(repo, RUN, [])
    with pytest.raises(CommitRefused):
        snap.freeze(repo, RUN, ["a/missing.py"])
    assert not (repo / "state" / "warp" / RUN / "frozen-snapshots").exists()


def test_freeze_refuses_an_external_id_already_recorded_with_different_blobs(repo):
    sid = "aaf49bc1" + "0" * 56
    snap.freeze(repo, RUN, {"a/one.py": "1" * 40}, snapshot_id=sid)
    assert snap.freeze(repo, RUN, {"a/one.py": "1" * 40}, snapshot_id=sid) == sid
    with pytest.raises(ValueError, match="already exists"):
        snap.freeze(repo, RUN, {"a/one.py": "2" * 40}, snapshot_id=sid)
    assert snap.load(repo, RUN, sid)["blobs"] == {"a/one.py": "1" * 40}


def test_diverged_names_edited_and_missing_paths_and_spawns_nothing(repo, monkeypatch):
    sid = snap.freeze(repo, RUN, ["a/one.py", "a/two.py"])
    rec = snap.load(repo, RUN, sid)

    def no_spawn(*_a, **_k):
        raise AssertionError("diverged must not spawn")

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    assert snap.diverged(repo, rec) == []
    (repo / "a" / "one.py").write_bytes(b"ONE = 99\n")
    assert snap.diverged(repo, rec) == ["a/one.py"]
    (repo / "a" / "two.py").unlink()
    assert snap.diverged(repo, rec) == ["a/one.py", "a/two.py"]


def test_diverged_compares_in_checkin_form_so_crlf_checkout_is_not_divergence(repo):
    (repo / ".gitattributes").write_bytes(b"*.py text eol=lf\n")
    sid = snap.freeze(repo, RUN, ["a/one.py"])
    (repo / "a" / "one.py").write_bytes(b"ONE = 1\r\n")
    assert snap.diverged(repo, snap.load(repo, RUN, sid)) == []


def test_diverged_counts_a_refused_checkin_form_as_diverged(repo, monkeypatch):
    sid = snap.freeze(repo, RUN, ["a/one.py"])
    from coordinator_core.ops.dispatch_emit import kept_work

    monkeypatch.setattr(kept_work, "checkin_form", lambda *_a: None)
    assert snap.diverged(repo, snap.load(repo, RUN, sid)) == ["a/one.py"]


def test_diverged_hashes_a_64_hex_frozen_sha_with_sha256(repo):
    data = b"ONE = 1\n"
    good = hashlib.sha256(b"blob %d\0" % len(data) + data).hexdigest()
    assert snap.diverged(repo, {"blobs": {"a/one.py": good}}) == []
    assert snap.diverged(repo, {"blobs": {"a/one.py": "0" * 64}}) == ["a/one.py"]
    assert snap.diverged(repo, {"blobs": {"a/one.py": _sha(data)}}) == []


def test_reattribute_moves_the_record_and_appends_the_old_run(repo):
    sid = snap.freeze(repo, OTHER, ["a/one.py"])
    moved = snap.reattribute(repo, snap.load(repo, OTHER, sid), RUN)
    assert moved["run_id"] == RUN and moved["reattributed_from"] == [OTHER]
    assert snap.load(repo, OTHER, sid) is None
    assert snap.load(repo, RUN, sid) == moved
    again = snap.reattribute(repo, moved, RUN)
    assert again == moved and snap.load(repo, RUN, sid)["reattributed_from"] == [OTHER]
    back = snap.reattribute(repo, moved, OTHER)
    assert back["reattributed_from"] == [OTHER, RUN] and snap.load(repo, RUN, sid) is None


def test_refreeze_of_an_equal_external_record_keeps_its_reattribution(repo):
    blobs = {"a/one.py": _sha(b"ONE = 1\n")}
    snap.freeze(repo, RUN, blobs, snapshot_id="ext-id")
    snap.reattribute(repo, snap.load(repo, RUN, "ext-id"), OTHER)
    assert snap.freeze(repo, OTHER, blobs, snapshot_id="ext-id") == "ext-id"
    assert snap.load(repo, OTHER, "ext-id")["reattributed_from"] == [RUN]


def test_create_exclusive_leaves_no_temp_file_and_refuses_an_existing_record(repo):
    target = repo / "rec" / "x.json"
    assert snap._create_exclusive(target, {"k": 1}) is True
    assert snap._create_exclusive(target, {"k": 2}) is False
    assert json.loads(target.read_text(encoding="utf-8")) == {"k": 1}
    assert [p.name for p in target.parent.iterdir()] == ["x.json"]
