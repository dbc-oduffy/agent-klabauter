"""Tests for the XS lane record leaf. Repos are hand-built loose git objects, so no test
spawns a process."""

from __future__ import annotations

import hashlib
import json
import zlib
from pathlib import Path

import pytest

from coordinator_core.session import xs_lane_budget as xb


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    p = git / "objects" / sha[:2] / sha[2:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(zlib.compress(raw))
    return sha


def _make_repo(tmp_path: Path, files: dict) -> tuple[Path, str]:
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    body = b""
    for rel, text in sorted(files.items()):
        (root / rel).write_text(text)
        body += b"100644 " + rel.encode() + b"\0" + bytes.fromhex(_obj(git, "blob", text.encode()))
    tree = _obj(git, "tree", body)
    commit = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
    return root, commit


@pytest.fixture
def repo(tmp_path):
    return _make_repo(tmp_path, {"a.py": "x\n"})


def test_open_writes_the_record_once(repo):
    root, sha = repo
    assert xb.read_lane(root, "s") is None
    assert xb.open_xs_lane(root, "s", sha) is True
    assert xb.open_xs_lane(root, "s", "0" * 40) is False
    assert xb.read_lane(root, "s") == {"kind": "xs", "base_sha": sha, "state": "open", "paths": []}


@pytest.mark.parametrize("kind,state", [("xs", "spent"), ("residue", "open")])
def test_an_existing_record_on_disk_reads_as_written_and_blocks_reopen(repo, kind, state):
    root, sha = repo
    record = {"kind": kind, "base_sha": sha, "state": state, "paths": ["a.py"]}
    p = xb.lane_path(root, "s")
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(record))
    assert xb.read_lane(root, "s") == record
    assert xb.open_xs_lane(root, "s", sha) is False


def test_lane_path_routes_through_shared_sessions_dir_resolver(repo, tmp_path, monkeypatch):
    from coordinator_core.session import core as _core

    root, sha = repo
    assert xb.lane_path(root, "s") == root / ".coordinator-local" / "coordinator-sessions" / "s" / "xs-lane.json"
    redirected = tmp_path / "elsewhere" / "coordinator-sessions"
    monkeypatch.setattr(_core, "_sessions_dir_resolve", lambda cwd: str(redirected))
    assert xb.open_xs_lane(root, "s", sha) is True
    assert (redirected / "s" / "xs-lane.json").is_file()
    assert not (root / ".coordinator-local" / "coordinator-sessions" / "s").exists()


@pytest.mark.parametrize(
    "raw",
    ["{not json", "[]", '{"kind": "xs"}', '{"kind": "zz", "state": "open", "base_sha": "", "paths": []}'],
)
def test_corrupt_record_reads_spent_and_blocks_reopen(repo, raw):
    root, sha = repo
    p = xb.lane_path(root, "s")
    p.parent.mkdir(parents=True)
    p.write_text(raw)
    rec = xb.read_lane(root, "s")
    assert rec["corrupt"] and rec["state"] == "spent"
    assert xb.open_xs_lane(root, "s", sha) is False
    assert p.read_text() == raw


@pytest.mark.parametrize("layout", ["", "2026-12"])
def test_touched_s_or_larger(repo, monkeypatch, layout):
    root, _ = repo
    from coordinator_core.session import scope

    def fake(touched, degraded=False):
        monkeypatch.setattr(
            scope, "_read_touch_record_as_legacy_lines",
            lambda sink: ([f"T 2026-01-01T00:00:00+00:00 {t}" for t in touched], degraded),
        )

    z = root / "state" / "sizings" / layout
    z.mkdir(parents=True)
    (z / "xs.yaml").write_text("estimate:\n  tshirt: XS\n")
    (z / "m.yaml").write_text("estimate:\n  tshirt: M\n")
    prefix = f"state/sizings/{layout}/" if layout else "state/sizings/"
    fake([])
    assert xb.touched_s_or_larger("s", root) is False
    fake(["a.py", prefix + "xs.yaml"])
    assert xb.touched_s_or_larger("s", root) is False
    fake([prefix + "xs.yaml", prefix + "m.yaml"])
    assert xb.touched_s_or_larger("s", root) is True
    fake([prefix + "gone.yaml"])
    assert xb.touched_s_or_larger("s", root) is True
    fake([prefix + "sub/deeper/m.yaml"])
    assert xb.touched_s_or_larger("s", root) is False
    fake([prefix + "m.yaml"], degraded=True)
    assert xb.touched_s_or_larger("s", root) is False
