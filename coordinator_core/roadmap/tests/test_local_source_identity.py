"""Tests for coordinator_core.roadmap.local_source_identity.verify_identity."""

from __future__ import annotations

import hashlib
import os

import pytest

from coordinator_core.roadmap import local_source_identity as lsi
from coordinator_core.roadmap.local_source_identity import verify_identity


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "engine"
    (root / "sub").mkdir(parents=True)
    contents = {"a.h": b"alpha", "sub/b.cpp": b"bravo", "c.txt": b"charlie"}
    for rel, data in contents.items():
        (root / rel).write_bytes(data)
    identity = {"root": str(root), "files": [{"path": r, "sha256": _sha(d)} for r, d in contents.items()]}
    return root, identity


def test_matching_digests_ok(tree):
    _, identity = tree
    out = verify_identity(identity)
    assert out["ok"] is True and out["kind"] == "ok"


def test_uppercase_digest_passes(tree):
    _, identity = tree
    identity["files"][0]["sha256"] = identity["files"][0]["sha256"].upper()
    assert verify_identity(identity)["ok"] is True


def test_changed_byte_names_file_with_digests(tree):
    root, identity = tree
    (root / "sub/b.cpp").write_bytes(b"bravX")
    out = verify_identity(identity)
    assert not out["ok"] and out["kind"] == "source-identity-mismatch"
    assert "sub/b.cpp" in out["detail"]
    assert out["files"] == [{"path": "sub/b.cpp", "expected": _sha(b"bravo"), "actual": _sha(b"bravX")}]


def test_every_mismatch_reported(tree):
    root, identity = tree
    (root / "a.h").write_bytes(b"x")
    (root / "c.txt").write_bytes(b"y")
    out = verify_identity(identity)
    assert out["kind"] == "source-identity-mismatch"
    assert [f["path"] for f in out["files"]] == ["a.h", "c.txt"]
    assert "a.h" in out["detail"] and "c.txt" in out["detail"]


def test_missing_file(tree):
    root, identity = tree
    (root / "c.txt").unlink()
    out = verify_identity(identity)
    assert out["kind"] == "source-identity-missing-file" and "c.txt" in out["detail"]


def test_directory_is_missing_not_raise(tree):
    root, identity = tree
    (root / "c.txt").unlink()
    (root / "c.txt").mkdir()
    out = verify_identity(identity)
    assert out["kind"] == "source-identity-missing-file" and "c.txt" in out["detail"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda i: i.update(root="relative/dir"),
        lambda i: i["files"][0].update(sha256="abc"),
        lambda i: i["files"][0].update(sha256="g" * 64),
        lambda i: i["files"][0].update(path="../outside.txt"),
        lambda i: i["files"][0].update(path="sub/../../outside.txt"),
        lambda i: i["files"][0].update(path="/etc/passwd"),
        lambda i: i.update(files=[]),
        lambda i: i.update(files="nope"),
        lambda i: i.pop("root"),
    ],
)
def test_malformed(tree, mutate):
    _, identity = tree
    mutate(identity)
    out = verify_identity(identity)
    assert not out["ok"] and out["kind"] == "source-identity-malformed"


def test_non_mapping_malformed():
    assert verify_identity(None)["kind"] == "source-identity-malformed"
    assert verify_identity([1])["kind"] == "source-identity-malformed"


def test_too_many_files(tree):
    root, _ = tree
    files = [{"path": "a.h", "sha256": _sha(b"alpha")}] * (lsi.MAX_IDENTITY_FILES + 1)
    out = verify_identity({"root": str(root), "files": files})
    assert out["kind"] == "source-identity-malformed"


def test_symlink_escape_malformed(tree, tmp_path):
    root, identity = tree
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, root / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    identity["files"].append({"path": "link.txt", "sha256": _sha(b"secret")})
    out = verify_identity(identity)
    assert out["kind"] == "source-identity-malformed" and "link.txt" in out["detail"]


def test_over_byte_cap_malformed(tree, monkeypatch):
    _, identity = tree
    monkeypatch.setattr(lsi, "MAX_IDENTITY_BYTES", 4)
    out = verify_identity(identity)
    assert out["kind"] == "source-identity-malformed" and "MAX_IDENTITY_BYTES" in out["detail"]


def test_cap_constant_is_64_mib():
    assert lsi.MAX_IDENTITY_BYTES == 64 * 1024 * 1024
