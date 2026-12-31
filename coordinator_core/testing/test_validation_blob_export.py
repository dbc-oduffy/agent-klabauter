"""validation_blob_export against throwaway repos built under tmp_path."""
import hashlib
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup
from coordinator_core.testing import validation_blob_export as vbe

pytestmark = [pytest.mark.spawns_process]

_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(repo, *args):
    return git_setup.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True, text=True, **_NO_CONSOLE,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q", ".")
    _git(root, "config", "core.autocrlf", "false")
    (root / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    (root / "pkg" / "b.bin").write_bytes(bytes(range(256)))
    (root / "pkg" / "copy.bin").write_bytes(bytes(range(256)))
    _git(root, "add", "a.txt", "pkg")
    _git(root, "commit", "-q", "-m", "first")
    return Path(os.path.realpath(root))


def _hashes(repo):
    a = _git(repo, "rev-parse", "HEAD:a.txt")
    b = _git(repo, "rev-parse", "HEAD:pkg/b.bin")
    return a, b


def _members(tar_path):
    with tarfile.open(tar_path) as tar:
        return {m.name: (m, tar.extractfile(m).read()) for m in tar.getmembers()}


def test_two_blobs_exported_with_every_receipt_field(repo, tmp_path):
    a, b = _hashes(repo)
    out = tmp_path / "v.tar"
    receipt = vbe.export_blobs(repo, "HEAD", [a, b], out, diff_digest="ab" * 32)

    head = _git(repo, "rev-parse", "HEAD")
    assert receipt["schema"] == "validation-export-receipt/v1"
    assert receipt["source_commit"] == head
    assert receipt["blob_hashes"] == [a, b]
    assert receipt["blobs"][0]["paths_in_source_commit"] == ["a.txt"]
    assert receipt["blobs"][1]["paths_in_source_commit"] == ["pkg/b.bin", "pkg/copy.bin"]
    assert receipt["blobs"][1]["size"] == 256
    assert receipt["attribution_supplied"] is False
    assert receipt["unresolved_hunk_attribution"] == []
    assert receipt["diff_stream_digest"] == "ab" * 32
    assert receipt["credit"] == "none"
    assert receipt["landing"] == "none"

    members = _members(out)
    assert sorted(members) == sorted([f"blobs/{a}", f"blobs/{b}", vbe.RECEIPT_NAME])
    assert members[f"blobs/{a}"][1] == b"one\r\ntwo\r\n"
    assert members[f"blobs/{b}"][1] == bytes(range(256))
    assert members[vbe.RECEIPT_NAME][1] == vbe.receipt_bytes(receipt)
    assert json.loads(members[vbe.RECEIPT_NAME][1]) == receipt
    assert hashlib.sha256(members[vbe.RECEIPT_NAME][1]).hexdigest() == vbe.receipt_sha256(receipt)
    assert vbe.RECEIPT_NAME == "validation-export-receipt.json"


def test_attribution_preserved_byte_equal_and_json_equal(repo, tmp_path):
    a, b = _hashes(repo)
    raw = b'{"hunks":  [ {"id": "h1", "owner": null} ],\n "note": "caf\xc3\xa9"}\n'
    attr = tmp_path / "attr.json"
    attr.write_bytes(raw)
    out = tmp_path / "v.tar"
    receipt = vbe.export_blobs(repo, "HEAD", [a, b], out, attribution=attr)

    members = _members(out)
    assert members[vbe.ATTRIBUTION_MEMBER][1] == raw
    assert receipt["attribution_supplied"] is True
    assert receipt["unresolved_hunk_attribution"] == json.loads(raw)
    assert receipt["unresolved_hunk_attribution_sha256"] == hashlib.sha256(raw).hexdigest()
    assert json.loads(members[vbe.RECEIPT_NAME][1])["unresolved_hunk_attribution"] == json.loads(raw)


def test_git_spawn_count_is_two_for_two_blobs(repo, tmp_path, monkeypatch):
    a, b = _hashes(repo)
    spawned = []

    class Counting(subprocess.Popen):
        def __init__(self, args, *a, **k):
            spawned.append(args)
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", Counting)
    calls = []
    real = vbe._run_git
    monkeypatch.setattr(vbe, "_run_git", lambda args, *r, **k: calls.append(args[0]) or real(args, *r, **k))
    vbe.export_blobs(repo, "HEAD", [a, b], tmp_path / "v.tar")
    assert calls == ["cat-file", "ls-tree"]
    assert len(spawned) == 2


def test_duplicate_blobs_deduplicated_in_first_order(repo, tmp_path):
    a, b = _hashes(repo)
    receipt = vbe.export_blobs(repo, "HEAD", [b, a, b.upper(), a], tmp_path / "v.tar")
    assert receipt["blob_hashes"] == [b, a]
    assert len([n for n in _members(tmp_path / "v.tar") if n.startswith("blobs/")]) == 2


@pytest.mark.parametrize("kind", ["unknown", "tree", "commit"])
def test_non_blob_refused_with_nothing_written(repo, tmp_path, kind):
    a, _ = _hashes(repo)
    bad = {
        "unknown": "0" * 40,
        "tree": _git(repo, "rev-parse", "HEAD^{tree}"),
        "commit": _git(repo, "rev-parse", "HEAD"),
    }[kind]
    out = tmp_path / "sub" / "v.tar"
    with pytest.raises(vbe.ExportError):
        vbe.export_blobs(repo, "HEAD", [a, bad], out)
    assert not out.exists()
    assert list(out.parent.glob("*")) == []


def test_unresolvable_commit_refused_with_nothing_written(repo, tmp_path):
    a, _ = _hashes(repo)
    out = tmp_path / "v.tar"
    with pytest.raises(vbe.ExportError):
        vbe.export_blobs(repo, "no-such-rev", [a], out)
    assert not out.exists()


def test_unparseable_attribution_is_usage_error(repo, tmp_path):
    a, _ = _hashes(repo)
    attr = tmp_path / "attr.json"
    attr.write_text("{not json")
    with pytest.raises(vbe.UsageError):
        vbe.export_blobs(repo, "HEAD", [a], tmp_path / "v.tar", attribution=attr)
    assert not (tmp_path / "v.tar").exists()


def test_short_hash_is_usage_error(repo, tmp_path):
    with pytest.raises(vbe.UsageError):
        vbe.export_blobs(repo, "HEAD", ["abcd"], tmp_path / "v.tar")


def test_same_inputs_give_identical_artifact(repo, tmp_path):
    a, b = _hashes(repo)
    vbe.export_blobs(repo, "HEAD", [a, b], tmp_path / "one.tar")
    vbe.export_blobs(repo, "HEAD", [a, b], tmp_path / "two.tar")
    assert (tmp_path / "one.tar").read_bytes() == (tmp_path / "two.tar").read_bytes()
    for m, _ in _members(tmp_path / "one.tar").values():
        assert (m.mtime, m.uid, m.gid, m.uname, m.gname, m.mode) == (0, 0, 0, "", "", 0o644)


def test_main_exit_codes_and_output(repo, tmp_path, capsys):
    a, b = _hashes(repo)
    out = tmp_path / "v.tar"
    assert vbe.main(["--repo", str(repo), "--commit", "HEAD", "--blob", a, "--blob", b, "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert str(out) in printed
    receipt = json.loads(_members(out)[vbe.RECEIPT_NAME][1])
    assert f"receipt_sha256: {vbe.receipt_sha256(receipt)}" in printed

    assert vbe.main(["--repo", str(repo), "--commit", "HEAD", "--out", str(out)]) == 2
    assert vbe.main(["--repo", str(repo), "--commit", "HEAD", "--blob", a, "--out", str(out), "--bogus"]) == 2
    assert vbe.main(["--repo", str(repo), "--commit", "HEAD", "--blob", "0" * 40, "--out", str(tmp_path / "x.tar")]) == 3
    assert not (tmp_path / "x.tar").exists()
    capsys.readouterr()
