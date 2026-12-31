"""In-process `.gitattributes` checkin normalization for `publish.py` and `publish_delta.py`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent
_LIB_DIR = _BIN_DIR.parent / "lib"

if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_crlf_gitattributes_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()

from coordinator_core.git.git_state import format_publish_trailers, read_commit  # noqa: E402
from coordinator_core.testing import git_setup
from percolate import publish_delta  # noqa: E402
from percolate.diff_commit import DestWrite, land_diff  # noqa: E402
from percolate.publish_delta import ColdReason, PublishBase, find_publish_base  # noqa: E402

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MANIFEST_REL = ".coordinator/expected-manifest.json"
_SIG = "a" * 64
_SRC_HEAD = "b" * 40


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    ).stdout


def _init_repo(root: Path, files: "dict[str, bytes]") -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
        _git(root, "config", k, v)
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return _git(root, "rev-parse", "HEAD").strip()


def _stage(root: Path, files: "dict[str, bytes]") -> "dict[str, Path]":
    entries: "dict[str, Path]" = {}
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        entries[rel] = p
    return entries


@pytest.fixture
def spawn_counter(monkeypatch):
    calls: "list[tuple]" = []
    real = subprocess.Popen.__init__

    def counting(self, *a, **k):
        calls.append(a)
        real(self, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", counting)
    return calls


def test_surviving_writes_normalizes_eol_crlf_and_respects_binary_without_spawns(tmp_path, spawn_counter):
    attrs = (
        b"*.cmd text eol=crlf\n"
        b"*.ps1 text eol=crlf\n"
        b"*.bin -text\n"
        b"assets/** binary\n"
    )
    dest = tmp_path / "dest"
    _init_repo(
        dest,
        {
            ".gitattributes": attrs,
            "bin/run.cmd": b"@echo off\necho ok\n",
            "scripts/setup.ps1": b"Write-Host 'hi'\n",
            "raw/data.bin": b"a\nb\n",
            "assets/keep.dat": b"x\ny\n",
        },
    )
    staging = tmp_path / "staging"
    entries = _stage(
        staging,
        {
            ".gitattributes": attrs,
            "bin/run.cmd": b"@echo off\r\necho ok\r\n",
            "scripts/setup.ps1": b"Write-Host 'hi'\r\n",
            "raw/data.bin": b"a\r\nb\r\n",
            "assets/keep.dat": b"x\r\ny\r\n",
        },
    )
    before = len(spawn_counter)
    unchanged: "list[DestWrite]" = []
    survivors, dels = publish._surviving_writes(dest, entries, [], unchanged_out=unchanged)
    assert len(spawn_counter) == before
    assert dels == []
    assert set(survivors) == {"raw/data.bin", "assets/keep.dat"}
    assert {w.rel for w in unchanged} == {".gitattributes", "bin/run.cmd", "scripts/setup.ps1"}
    by_rel = {w.rel: w for w in unchanged}
    assert by_rel["bin/run.cmd"].data == b"@echo off\necho ok\n"
    assert by_rel["scripts/setup.ps1"].data == b"Write-Host 'hi'\n"


def test_surviving_writes_and_manifest_use_staged_gitattributes_and_nested_overrides(tmp_path, spawn_counter):
    dest = tmp_path / "dest"
    _init_repo(dest, {"seed.txt": b"seed\n"})
    staging = tmp_path / "staging"
    attrs_root = b"*.cmd text eol=crlf\n*.ps1 text eol=crlf\n"
    attrs_sub = b"*.cmd -text\n"
    entries = _stage(
        staging,
        {
            ".gitattributes": attrs_root,
            "sub/.gitattributes": attrs_sub,
            "bin/run.cmd": b"@echo off\r\n",
            "bin/setup.ps1": b"Write-Host 1\r\n",
            "sub/keep.cmd": b"@echo raw\r\n",
            "seed.txt": b"seed\n",
        },
    )
    before = len(spawn_counter)
    survivors, _ = publish._surviving_writes(dest, entries, [])
    manifest_raw = publish._expected_manifest_bytes(
        dest,
        survivors,
        [],
        _SRC_HEAD,
        head_paths=publish._head_tree_blob_shas(dest),
    )
    assert len(spawn_counter) == before
    assert manifest_raw is not None
    doc = json.loads(manifest_raw.decode("utf-8"))
    assert doc["paths"] == {
        ".gitattributes": _blob(attrs_root),
        "sub/.gitattributes": _blob(attrs_sub),
        "bin/run.cmd": _blob(b"@echo off\n"),
        "bin/setup.ps1": _blob(b"Write-Host 1\n"),
        "sub/keep.cmd": _blob(b"@echo raw\r\n"),
        "seed.txt": _blob(b"seed\n"),
    }


def test_land_diff_and_tree_gate_commit_lf_blobs_for_crlf_survivors(tmp_path):
    dest = tmp_path / "dest"
    attrs = b"*.cmd text eol=crlf\n*.ps1 text eol=crlf\n*.bin -text\n"
    _init_repo(dest, {".gitattributes": attrs, "seed.txt": b"seed\n"})
    head_paths = publish._head_tree_blob_shas(dest)
    survivors = {
        "bin/run.cmd": DestWrite("bin/run.cmd", b"@echo off\r\necho hi\r\n", 0o100644),
        "scripts/go.ps1": DestWrite("scripts/go.ps1", b"Write-Host 'go'\r\n", 0o100644),
        "raw/keep.bin": DestWrite("raw/keep.bin", b"a\r\n\x00b\r\n", 0o100644),
    }
    manifest_raw = publish._expected_manifest_bytes(dest, survivors, [], _SRC_HEAD, head_paths=head_paths)
    assert manifest_raw is not None
    survivors[_MANIFEST_REL] = DestWrite(_MANIFEST_REL, manifest_raw, 0o100644)

    expected_tree = publish._expected_tree_for_land(dest, survivors)
    tree_gate = publish._expected_manifest_tree_gate(dest, manifest_raw)
    msg = "publish" + format_publish_trailers(round_id="r1", source_head=_SRC_HEAD, signature=_SIG)
    outcome = land_diff(
        dest,
        list(survivors.values()),
        [],
        msg,
        commit=True,
        expected_tree=expected_tree,
        validate_tree=tree_gate,
    )
    assert outcome.commit_sha is not None
    assert _git(dest, "status", "--porcelain").strip() == ""
    assert (dest / "bin" / "run.cmd").read_bytes() == b"@echo off\r\necho hi\r\n"
    assert _git(dest, "cat-file", "-p", "HEAD:bin/run.cmd") == "@echo off\necho hi\n"
    assert _git(dest, "cat-file", "-p", "HEAD:scripts/go.ps1") == "Write-Host 'go'\n"
    assert isinstance(find_publish_base(dest), PublishBase)


def test_tree_gate_and_base_bytes_differ_accept_legacy_smudged_crlf_and_reject_real_drift(tmp_path, spawn_counter):
    dest = tmp_path / "dest"
    attrs = b"*.cmd text eol=crlf\n*.ps1 text eol=crlf\n*.bin -text\n"
    _init_repo(
        dest,
        {
            ".gitattributes": attrs,
            "bin/run.cmd": b"@echo off\r\necho ok\r\n",
            "scripts/setup.ps1": b"Write-Host 'ok'\r\n",
            "raw/data.bin": b"keep\n",
        },
    )
    legacy_manifest = json.dumps(
        {
            "schema": 1,
            "source_head": _SRC_HEAD,
            "paths": {
                ".gitattributes": _blob(attrs),
                "bin/run.cmd": _blob(b"@echo off\r\necho ok\r\n"),
                "scripts/setup.ps1": _blob(b"Write-Host 'ok'\r\n"),
                "raw/data.bin": _blob(b"keep\n"),
            },
        },
        sort_keys=True,
        indent=2,
    ).encode("utf-8")
    (dest / ".coordinator").mkdir(exist_ok=True)
    (dest / _MANIFEST_REL).write_bytes(legacy_manifest)
    _git(dest, "add", _MANIFEST_REL)
    _git(
        dest,
        "commit",
        "-q",
        "-m",
        "legacy" + format_publish_trailers(round_id="r0", source_head=_SRC_HEAD, signature=_SIG),
    )

    head_sha = _git(dest, "rev-parse", "HEAD").strip()
    info = read_commit(dest, head_sha)
    assert info is not None
    before = len(spawn_counter)
    assert publish_delta._base_bytes_differ(dest, info.tree) is None
    assert find_publish_base(dest) == PublishBase(head_sha, _SRC_HEAD, _SIG)
    publish._expected_manifest_tree_gate(dest, legacy_manifest)(info.tree)
    assert len(spawn_counter) == before

    bad_cmd_manifest = json.dumps(
        {
            "schema": 1,
            "source_head": _SRC_HEAD,
            "paths": {
                ".gitattributes": _blob(attrs),
                "bin/run.cmd": _blob(b"@echo off\r\necho WRONG\r\n"),
                "scripts/setup.ps1": _blob(b"Write-Host 'ok'\r\n"),
                "raw/data.bin": _blob(b"keep\n"),
            },
        },
        sort_keys=True,
        indent=2,
    ).encode("utf-8")
    (dest / _MANIFEST_REL).write_bytes(bad_cmd_manifest)
    _git(dest, "add", _MANIFEST_REL)
    _git(
        dest,
        "commit",
        "-q",
        "-m",
        "bad-cmd" + format_publish_trailers(round_id="r1", source_head=_SRC_HEAD, signature=_SIG),
    )
    assert find_publish_base(dest) == ColdReason("base-bytes-differ", "bin/run.cmd")
    bad_info = read_commit(dest, _git(dest, "rev-parse", "HEAD").strip())
    assert bad_info is not None
    with pytest.raises(RuntimeError, match="bin/run.cmd"):
        publish._expected_manifest_tree_gate(dest, bad_cmd_manifest)(bad_info.tree)

    bad_bin_manifest = json.dumps(
        {
            "schema": 1,
            "source_head": _SRC_HEAD,
            "paths": {
                ".gitattributes": _blob(attrs),
                "bin/run.cmd": _blob(b"@echo off\necho ok\n"),
                "scripts/setup.ps1": _blob(b"Write-Host 'ok'\n"),
                "raw/data.bin": _blob(b"keep\r\n"),
            },
        },
        sort_keys=True,
        indent=2,
    ).encode("utf-8")
    (dest / _MANIFEST_REL).write_bytes(bad_bin_manifest)
    _git(dest, "add", _MANIFEST_REL)
    _git(
        dest,
        "commit",
        "-q",
        "-m",
        "bad-bin" + format_publish_trailers(round_id="r2", source_head=_SRC_HEAD, signature=_SIG),
    )
    assert find_publish_base(dest) == ColdReason("base-bytes-differ", "raw/data.bin")
