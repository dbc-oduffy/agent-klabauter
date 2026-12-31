"""`ceremony.commit_v2` refuses a binary or oversize `state/` blob in-process; every refusal asserts HEAD is unmoved."""

from __future__ import annotations

import gzip
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _head(repo: Path) -> str:
    return _git(["rev-parse", "HEAD"], repo).strip()


def _write(repo: Path, rel: str, data: bytes) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(data)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    _write(r, "state/warp/w/old.bin", b"\x00\x01binary-seed")
    _write(r, "state/warp/w/halted.json", b"{}\n")
    _write(r, "src/code.bin", b"\x00\x01")
    _git(["add", "-A"], r)
    _git(["commit", "-q", "-m", "seed"], r)
    return r


def _commit(repo: Path, rel: str, deleted: bool = False) -> dict:
    args = {"paths": [], "deleted_paths": [rel]} if deleted else {"paths": [rel]}
    message = "remove the old blob\n" if deleted else "edit\n"
    return commit_v2._handler({**args, "message": message}, repo_root=repo / ".git")


def test_binary_state_blob_is_refused(repo) -> None:
    _write(repo, "state/warp/w/new.bin", b"\x00\x01\x02")
    before = _head(repo)
    result = _commit(repo, "state/warp/w/new.bin")
    assert result["committed"] is False, result
    assert "state_blob_gate" in result["error"]
    assert "state/warp/w/new.bin: binary" in result["error"]
    assert _head(repo) == before


def test_oversize_state_blob_is_refused(repo) -> None:
    _write(repo, "state/warp/w/big.txt", b"a" * (STATE_BLOB_MAX_BYTES + 1))
    before = _head(repo)
    result = _commit(repo, "state/warp/w/big.txt")
    assert result["committed"] is False, result
    assert "state_blob_gate" in result["error"]
    assert "STATE_BLOB_MAX_BYTES" in result["error"]
    assert "paths.scratch_root" in result["error"] and "paths.build_root" in result["error"]
    assert _head(repo) == before


def test_refused_text_is_told_the_evidence_home_and_its_gzip_then_lands(repo) -> None:
    data = b"evidence line\n" * (STATE_BLOB_MAX_BYTES // 10)
    _write(repo, "state/audits/packet.txt", data)
    result = _commit(repo, "state/audits/packet.txt")
    assert result["committed"] is False, result
    for needle in ("state/run-evidence/<topic>/", "split", "gzip", "throwaway output goes under paths.scratch_root"):
        assert needle in result["error"]

    rel = "state/run-evidence/topic/packet.txt.gz"
    packed = gzip.compress(data)
    assert len(packed) <= STATE_BLOB_MAX_BYTES
    _write(repo, rel, packed)
    result = _commit(repo, rel)
    assert result["committed"] is True, result
    landed = subprocess.run(
        ["git", "cat-file", "blob", f"HEAD:{rel}"], cwd=str(repo), check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    assert landed == packed
    assert gzip.decompress(landed) == data


def test_remedy_survives_the_five_diagnostic_cut(repo) -> None:
    rels = [f"state/warp/w/{i}.bin" for i in range(6)]
    for rel in rels:
        _write(repo, rel, b"\x00\x01")
    result = commit_v2._handler({"paths": rels, "message": "edit\n"}, repo_root=repo / ".git")
    assert result["committed"] is False, result
    assert "state/run-evidence/<topic>/" in result["error"]
    assert "state/warp/w/4.bin: binary" in result["error"]


def _seed_oversize(repo: Path, rel: str, data: bytes) -> None:
    _write(repo, rel, data)
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed oversize"], repo)


def test_size_neutral_edit_of_tracked_oversize_blob_is_grandfathered(repo) -> None:
    rel = "state/audits/register.yaml"
    _seed_oversize(repo, rel, b"a" * (STATE_BLOB_MAX_BYTES + 10))
    _write(repo, rel, b"b" * (STATE_BLOB_MAX_BYTES + 10))
    result = _commit(repo, rel)
    assert result["committed"] is True, result
    assert result["grandfathered_state_blobs"] == [rel]
    assert any(rel in w for w in result["warnings"])


def test_shrinking_tracked_oversize_blob_is_grandfathered(repo) -> None:
    rel = "state/audits/register.yaml"
    _seed_oversize(repo, rel, b"a" * (STATE_BLOB_MAX_BYTES + 10))
    _write(repo, rel, b"b" * (STATE_BLOB_MAX_BYTES + 1))
    result = _commit(repo, rel)
    assert result["committed"] is True, result
    assert result["grandfathered_state_blobs"] == [rel]


def test_grown_tracked_oversize_blob_is_refused(repo) -> None:
    rel = "state/audits/register.yaml"
    _seed_oversize(repo, rel, b"a" * (STATE_BLOB_MAX_BYTES + 10))
    _write(repo, rel, b"b" * (STATE_BLOB_MAX_BYTES + 11))
    before = _head(repo)
    result = _commit(repo, rel)
    assert result["committed"] is False, result
    assert "state_blob_gate" in result["error"]
    assert _head(repo) == before


def test_small_text_state_blob_is_accepted(repo) -> None:
    _write(repo, "state/warp/w/halted.json", b'{"a": 1}\n')
    result = _commit(repo, "state/warp/w/halted.json")
    assert result["committed"] is True, result


def test_binary_outside_state_is_accepted(repo) -> None:
    _write(repo, "src/code.bin", b"\x00\x01\x02")
    result = _commit(repo, "src/code.bin")
    assert result["committed"] is True, result


_RUN = "warp-2026-12-11-halt-blob-sample"


def test_halt_commit_with_400kb_withheld_file_lands_no_blob_and_passes_gate(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halt_tree_evict
    from coordinator_core.ops.dispatch_emit.halted_run_close_commit import commit_close_records
    from coordinator_core.ops.state_commit_policy import state_blob_violations

    big = b"x" * (400 * 1024)
    _write(repo, "src/big.txt", big)
    record_dir = repo / "state" / "warp" / _RUN
    halt_tree_evict.evict(repo, record_dir, ["src/big.txt"])
    _write(repo, f"state/warp/{_RUN}/halted.json", b'{"status": "halted"}\n')
    withheld = list((record_dir / halt_tree_evict.BLOBS_DIR).iterdir())
    assert len(withheld) == 1 and withheld[0].stat().st_size > STATE_BLOB_MAX_BYTES

    result = commit_close_records(repo, _RUN, record_dir, "halt record\n", closed=False)
    assert "records_commit_error" not in result, result

    tracked = _git(["ls-tree", "-r", "--name-only", "HEAD"], repo).splitlines()
    assert f"state/warp/{_RUN}/halted.json" in tracked
    assert not [p for p in tracked if "withheld-blobs" in p or p.endswith("evicted.json")]
    state_tracked = [p for p in tracked if p.startswith(f"state/warp/{_RUN}/")]
    assert state_blob_violations(state_tracked, lambda p: (repo / p).read_bytes()) == []


def test_withheld_blob_path_is_not_a_cross_box_record_but_oversize_one_is_refused(repo) -> None:
    from coordinator_core.ops.state_commit_policy import is_cross_box_record

    rel = f"state/warp/{_RUN}/withheld-blobs/f4ac95ae37"
    assert is_cross_box_record(rel) is False
    assert is_cross_box_record(f"state/warp/{_RUN}/halted.json") is True
    _write(repo, rel, b"a" * (400 * 1024))
    before = _head(repo)
    result = _commit(repo, rel)
    assert result["committed"] is False, result
    assert "state_blob_gate" in result["error"]
    assert _head(repo) == before


def test_deleting_a_tracked_binary_state_blob_is_accepted(repo) -> None:
    (repo / "state/warp/w/old.bin").unlink()
    result = _commit(repo, "state/warp/w/old.bin", deleted=True)
    assert result["committed"] is True, result
