"""`ceremony.commit_v2` refuses a binary or oversize `state/` blob in-process; every refusal asserts HEAD is unmoved."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(args, cwd) -> str:
    return subprocess.run(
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


def test_deleting_a_tracked_binary_state_blob_is_accepted(repo) -> None:
    (repo / "state/warp/w/old.bin").unlink()
    result = _commit(repo, "state/warp/w/old.bin", deleted=True)
    assert result["committed"] is True, result
