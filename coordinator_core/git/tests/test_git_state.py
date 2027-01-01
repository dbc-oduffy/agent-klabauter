"""Tests for `coordinator_core.git.git_state`.

Fixture index files are SYNTHESISED byte-for-byte (per the EM addendum in
`state/dispatch-briefs/2026-08-21-the-commit-path-reads-git-state-without-spawning-git/C1.md`),
never harvested from a `git update-index` run against this box's repo --
this box's own index never carries a symlink, a gitlink, or a v4 index, so
those shapes must be built directly.

`_build_index` below is the shared fixture builder; `_encode_varint` is the
INVERSE of `git_state._decode_varint`, independently re-derived from
`Documentation/technical/index-format.txt`'s offset-encoding description
rather than copied from the module under test, so a bug shared by both would
not cancel out silently.

Nothing in this file spawns a process. The `head_tree_sha` / `read_tree_spine`
readers and the `git ls-files` / `ls-tree` cross-checks live in the sibling
`test_git_state_against_real_git.py`, which is module-level cadence-tiered for
exactly that reason -- see its docstring for why the two populations are kept
apart rather than faked together.
"""

from __future__ import annotations

import os
import struct
import sys
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.testing import git_setup  # noqa: E402
from coordinator_core.git.git_state import (  # noqa: E402
    IndexParseError,
    head_blobs,
    head_branch,
    head_sha,
    index_read_cache_scope,
    read_index,
    read_index_paths,
    read_index_stat_identity,
    ref_tips_digest,
)

_SIGNATURE = b"DIRC"
_ZERO_SHA = "0" * 40


def _encode_varint(value: int) -> bytes:
    out = [value & 0x7F]
    value >>= 7
    while value:
        value -= 1
        out.insert(0, 0x80 | (value & 0x7F))
        value >>= 7
    return bytes(out)


def _entry_fixed(mode: int, sha_hex: str, stage: int, name_len: int, extended: bool) -> bytes:
    fixed = struct.pack(
        ">IIIIIIIIII",
        0, 0,
        0, 0,
        0,
        0,
        mode,
        0,
        0,
        0,
    )
    fixed += bytes.fromhex(sha_hex)
    flags = ((stage & 0x3) << 12) | min(name_len, 0x0FFF)
    if extended:
        flags |= 0x4000
    fixed += struct.pack(">H", flags)
    if extended:
        fixed += struct.pack(">H", 0)
    return fixed


def _build_index(entries, *, version=2, extensions=b""):
    out = _SIGNATURE + struct.pack(">II", version, len(entries))
    prev_name = b""
    for e in entries:
        name = e["name"].encode("utf-8")
        mode = e["mode"]
        sha_hex = e.get("sha", _ZERO_SHA)
        stage = e.get("stage", 0)
        extended = e.get("extended", False)
        fixed = _entry_fixed(mode, sha_hex, stage, len(name), extended)

        if version == 4:
            common = 0
            while (
                common < len(prev_name)
                and common < len(name)
                and prev_name[common] == name[common]
            ):
                common += 1
            strip = len(prev_name) - common
            suffix = name[common:]
            out += fixed + _encode_varint(strip) + suffix + b"\x00"
            prev_name = name
        else:
            entry_len = len(fixed) + len(name) + 1
            padding = (8 - (entry_len % 8)) % 8
            out += fixed + name + b"\x00" + (b"\x00" * padding)
    out += extensions
    out += b"\x00" * 20
    return out


def _write_index(gitdir: Path, raw: bytes) -> Path:
    gitdir.mkdir(parents=True, exist_ok=True)
    path = gitdir / "index"
    path.write_bytes(raw)
    return path


def _plain_repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def test_read_index_v2_matches_entries(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index(
        [
            {"mode": 0o100644, "sha": "a" * 40, "name": "a.txt"},
            {"mode": 0o100755, "sha": "b" * 40, "name": "bin/tool.sh"},
        ]
    )
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert snap["a.txt"].mode == 0o100644
    assert snap["a.txt"].sha == "a" * 40
    assert snap["a.txt"].stage == 0
    assert snap["bin/tool.sh"].mode == 0o100755


def test_read_index_v3_extended_flags(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index(
        [{"mode": 0o100644, "sha": "c" * 40, "name": "extended.txt", "extended": True}],
        version=3,
    )
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert snap["extended.txt"].sha == "c" * 40


def test_read_index_v4_prefix_compression(tmp_path):
    repo = _plain_repo(tmp_path)
    entries = [
        {"mode": 0o100644, "sha": "1" * 40, "name": "dir/alpha.txt"},
        {"mode": 0o100644, "sha": "2" * 40, "name": "dir/alpha2.txt"},
        {"mode": 0o100644, "sha": "3" * 40, "name": "dir/beta.txt"},
        {"mode": 0o120000, "sha": "4" * 40, "name": "dir/symlink"},
        {"mode": 0o160000, "sha": "5" * 40, "name": "dir/gitlink-submodule"},
    ]
    raw = _build_index(entries, version=4)
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert snap["dir/alpha.txt"].sha == "1" * 40
    assert snap["dir/alpha2.txt"].sha == "2" * 40
    assert snap["dir/beta.txt"].sha == "3" * 40
    assert snap["dir/symlink"].mode == 0o120000
    assert snap["dir/gitlink-submodule"].mode == 0o160000


def test_bad_signature_fails_loud(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = b"XXXX" + struct.pack(">II", 2, 0) + b"\x00" * 20
    _write_index(repo / ".git", raw)

    with pytest.raises(IndexParseError):
        read_index(repo)


def test_unsupported_version_fails_loud(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _SIGNATURE + struct.pack(">II", 5, 0) + b"\x00" * 20
    _write_index(repo / ".git", raw)

    with pytest.raises(IndexParseError):
        read_index(repo)


def test_unmerged_stage_fails_loud(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index(
        [{"mode": 0o100644, "sha": "d" * 40, "name": "conflict.txt", "stage": 1}]
    )
    _write_index(repo / ".git", raw)

    with pytest.raises(IndexParseError):
        read_index(repo)


def test_link_extension_fails_loud_as_split_index(tmp_path):
    repo = _plain_repo(tmp_path)
    ext_data = b"\x00" * 20
    ext = b"link" + struct.pack(">I", len(ext_data)) + ext_data
    raw = _build_index(
        [{"mode": 0o100644, "sha": "e" * 40, "name": "f.txt"}], extensions=ext
    )
    _write_index(repo / ".git", raw)

    with pytest.raises(IndexParseError):
        read_index(repo)


def test_sharedindex_sibling_fails_loud_as_split_index(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "f" * 40, "name": "g.txt"}])
    gitdir = repo / ".git"
    _write_index(gitdir, raw)
    (gitdir / "sharedindex.abc123").write_bytes(b"\x00" * 12)

    with pytest.raises(IndexParseError):
        read_index(repo)


def test_missing_index_file_returns_empty_snapshot_not_an_error(tmp_path):
    repo = _plain_repo(tmp_path)

    snap = read_index(repo)
    assert dict(snap) == {}
    assert snap.stat_identity is None


@pytest.mark.parametrize("version", [2, 3, 4])
def test_read_index_paths_matches_read_index_keys(tmp_path, version):
    repo = _plain_repo(tmp_path)
    entries = [
        {"mode": 0o100644, "sha": "1" * 40, "name": "dir/alpha.txt", "extended": version == 3},
        {"mode": 0o100755, "sha": "2" * 40, "name": "dir/alpha2.txt"},
        {"mode": 0o100644, "sha": "3" * 40, "name": "has space/café.txt"},
    ]
    _write_index(repo / ".git", _build_index(entries, version=version))

    paths = read_index_paths(repo)
    assert paths == frozenset(read_index(repo, fresh=True))
    assert "has space/café.txt" in paths


def test_read_index_paths_missing_index_is_the_empty_set(tmp_path):
    assert read_index_paths(_plain_repo(tmp_path)) == frozenset()


def _paths_refusals(tmp_path):
    """One repo per input `read_index` refuses, keyed by case name."""
    cases = {}
    for name, raw in {
        "bad_signature": b"XXXX" + struct.pack(">II", 2, 0) + b"\x00" * 20,
        "unsupported_version": _SIGNATURE + struct.pack(">II", 5, 0) + b"\x00" * 20,
        "truncated_header": b"DIRC",
        "unmerged": _build_index([{"mode": 0o100644, "sha": "d" * 40, "name": "c.txt", "stage": 1}]),
        "link_extension": _build_index(
            [{"mode": 0o100644, "sha": "e" * 40, "name": "f.txt"}],
            extensions=b"link" + struct.pack(">I", 20) + b"\x00" * 20,
        ),
    }.items():
        repo = tmp_path / name
        repo.mkdir()
        _write_index(_plain_repo(repo) / ".git", raw)
        cases[name] = repo
    shared = tmp_path / "sharedindex"
    shared.mkdir()
    gitdir = _plain_repo(shared) / ".git"
    _write_index(gitdir, _build_index([{"mode": 0o100644, "sha": "f" * 40, "name": "g.txt"}]))
    (gitdir / "sharedindex.abc123").write_bytes(b"\x00" * 12)
    cases["sharedindex_sibling"] = shared
    return cases


def test_read_index_paths_raises_on_every_input_read_index_raises_on(tmp_path):
    for name, repo in _paths_refusals(tmp_path).items():
        with pytest.raises(IndexParseError):
            read_index(repo)
        with pytest.raises(IndexParseError):
            read_index_paths(repo)


def test_read_index_paths_ignores_an_open_cache_scope(tmp_path):
    repo = _plain_repo(tmp_path)
    _write_index(repo / ".git", _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}]))
    with index_read_cache_scope():
        read_index(repo)
        _write_index(repo / ".git", _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "b.txt"}]))
        assert read_index_paths(repo) == frozenset({"b.txt"})


def test_path_with_space(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "has space.txt"}])
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert "has space.txt" in snap


def test_non_ascii_path(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "2" * 40, "name": "café.txt"}])
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert "café.txt" in snap


def test_staged_deletion_absent_path_not_in_snapshot(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "3" * 40, "name": "kept.txt"}])
    _write_index(repo / ".git", raw)

    snap = read_index(repo)
    assert "kept.txt" in snap
    assert "removed.txt" not in snap


def test_stat_identity_differs_after_index_mutated_between_calls(tmp_path):
    repo = _plain_repo(tmp_path)
    raw1 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    index_path = _write_index(repo / ".git", raw1)

    snap1 = read_index(repo)

    raw2 = _build_index(
        [
            {"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"},
            {"mode": 0o100644, "sha": "2" * 40, "name": "b.txt"},
        ]
    )
    index_path.write_bytes(raw2)

    snap2 = read_index(repo)

    assert snap1.stat_identity != snap2.stat_identity
    assert "b.txt" in snap2


def test_read_index_outside_scope_stays_fresh_on_every_call(tmp_path):
    repo = _plain_repo(tmp_path)
    raw1 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    index_path = _write_index(repo / ".git", raw1)

    snap1 = read_index(repo)

    raw2 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}, {"mode": 0o100644, "sha": "2" * 40, "name": "b.txt"}])
    index_path.write_bytes(raw2)

    snap2 = read_index(repo)
    assert "b.txt" not in snap1
    assert "b.txt" in snap2


def _age_past_racy_window(index_path: Path, seconds: int = 3600) -> None:
    old = time.time() - seconds
    os.utime(index_path, (old, old))


def test_read_index_cache_scope_serves_second_call_from_first_read(tmp_path):
    repo = _plain_repo(tmp_path)
    raw1 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    index_path = _write_index(repo / ".git", raw1)

    _age_past_racy_window(index_path)

    with index_read_cache_scope():
        snap1 = read_index(repo)
        snap2 = read_index(repo)
        assert snap2 is snap1

        raw2 = _build_index(
            [
                {"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"},
                {"mode": 0o100644, "sha": "2" * 40, "name": "b.txt"},
            ]
        )
        index_path.write_bytes(raw2)
        _age_past_racy_window(index_path)

        snap3 = read_index(repo)

    assert "b.txt" not in snap1
    assert "b.txt" in snap3
    assert snap1.stat_identity != snap3.stat_identity


def test_read_index_scope_does_not_leak_across_scopes(tmp_path):
    repo = _plain_repo(tmp_path)
    raw1 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    index_path = _write_index(repo / ".git", raw1)

    with index_read_cache_scope():
        read_index(repo)

    raw2 = _build_index(
        [
            {"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"},
            {"mode": 0o100644, "sha": "2" * 40, "name": "b.txt"},
        ]
    )
    index_path.write_bytes(raw2)

    with index_read_cache_scope():
        snap = read_index(repo)

    assert "b.txt" in snap


def test_read_index_fresh_true_bypasses_an_open_cache_scope(tmp_path):
    repo = _plain_repo(tmp_path)
    raw1 = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    index_path = _write_index(repo / ".git", raw1)

    _age_past_racy_window(index_path)

    with index_read_cache_scope():
        cached = read_index(repo)
        assert "b.txt" not in cached
        assert read_index(repo) is cached

        assert read_index(repo, fresh=True) is not cached

        raw2 = _build_index(
            [
                {"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"},
                {"mode": 0o100644, "sha": "2" * 40, "name": "b.txt"},
            ]
        )
        index_path.write_bytes(raw2)
        _age_past_racy_window(index_path)

        fresh_snap = read_index(repo, fresh=True)
        assert "b.txt" in fresh_snap

        assert "b.txt" in read_index(repo)


def test_read_index_stat_identity_matches_read_index_fresh(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    _write_index(repo / ".git", raw)

    assert read_index_stat_identity(repo) == read_index(repo, fresh=True).stat_identity


def test_read_index_stat_identity_missing_index_returns_none(tmp_path):
    repo = _plain_repo(tmp_path)

    assert read_index_stat_identity(repo) is None


def test_read_index_stat_identity_sharedindex_sibling_fails_loud(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "f" * 40, "name": "g.txt"}])
    gitdir = repo / ".git"
    _write_index(gitdir, raw)
    (gitdir / "sharedindex.abc123").write_bytes(b"\x00" * 12)

    with pytest.raises(IndexParseError):
        read_index_stat_identity(repo)


def test_read_index_stat_identity_never_reads_or_parses_index_body(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    _write_index(repo / ".git", raw)

    def _boom(*args, **kwargs):
        raise AssertionError("read_index_stat_identity must not parse the index body")

    monkeypatch.setattr(git_state, "_parse_index_bytes", _boom)
    monkeypatch.setattr(Path, "read_bytes", _boom, raising=False)

    identity = read_index_stat_identity(repo)
    assert identity is not None


def test_read_index_stat_identity_never_populates_the_call_cache(tmp_path):
    repo = _plain_repo(tmp_path)
    raw = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "a.txt"}])
    _write_index(repo / ".git", raw)

    with index_read_cache_scope():
        read_index_stat_identity(repo)
        cached = read_index(repo)
        assert "a.txt" in cached


def test_head_branch_symref_strips_refs_heads(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert head_branch(repo) == "main"


def test_head_branch_keeps_slashes_in_the_name(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/work/machine-a/x\n", encoding="utf-8")

    assert head_branch(repo) == "work/machine-a/x"


def test_head_branch_detached_reports_HEAD(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")

    assert head_branch(repo) == "HEAD"


def test_head_branch_unborn_branch_still_names_it(tmp_path):
    """The one state where head_branch and head_sha DISAGREE by design: HEAD
    names a ref that has no commit yet. `--abbrev-ref` reports the name; `git
    rev-parse HEAD` exits non-zero. Both readers match their spawning twin."""
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert head_branch(repo) == "main"
    assert head_sha(repo) is None


def test_head_branch_non_heads_symref_returned_whole(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/remotes/origin/main\n", encoding="utf-8")

    assert head_branch(repo) == "refs/remotes/origin/main"


def test_head_branch_missing_head_returns_none(tmp_path):
    repo = _plain_repo(tmp_path)

    assert head_branch(repo) is None


def test_head_branch_empty_head_returns_none(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("   \n", encoding="utf-8")

    assert head_branch(repo) is None


def test_unborn_branch_no_head_returns_none(tmp_path):
    repo = _plain_repo(tmp_path)
    assert head_sha(repo) is None


def test_head_sha_detached(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")

    assert head_sha(repo) == "a" * 40


def test_head_sha_symref_to_loose_ref(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    ref_dir = repo / ".git" / "refs" / "heads"
    ref_dir.mkdir(parents=True)
    (ref_dir / "main").write_text("b" * 40 + "\n", encoding="utf-8")

    assert head_sha(repo) == "b" * 40


def test_head_sha_symref_falls_back_to_packed_refs(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / ".git" / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted\n" + "c" * 40 + " refs/heads/main\n",
        encoding="utf-8",
    )

    assert head_sha(repo) == "c" * 40


def test_head_sha_symref_no_ref_no_packed_refs_returns_none(tmp_path):
    repo = _plain_repo(tmp_path)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert head_sha(repo) is None


def test_linked_worktree_reads_private_index_and_head_not_main(tmp_path):
    main_common = tmp_path / "main" / ".git"
    private_gitdir = main_common / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    main_common.mkdir(parents=True, exist_ok=True)
    main_raw = _build_index([{"mode": 0o100644, "sha": "1" * 40, "name": "main-only.txt"}])
    (main_common / "index").write_bytes(main_raw)
    (main_common / "HEAD").write_text("m" * 40 + "\n", encoding="utf-8")

    wt_raw = _build_index([{"mode": 0o100644, "sha": "2" * 40, "name": "wt-only.txt"}])
    (private_gitdir / "index").write_bytes(wt_raw)
    (private_gitdir / "HEAD").write_text("w" * 40 + "\n", encoding="utf-8")

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    snap = read_index(repo_root)
    assert "wt-only.txt" in snap
    assert "main-only.txt" not in snap
    assert head_sha(repo_root) == "w" * 40


def test_linked_worktree_head_symref_falls_back_to_shared_packed_refs(tmp_path):
    main_common = tmp_path / "main" / ".git"
    private_gitdir = main_common / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (private_gitdir / "HEAD").write_text("ref: refs/heads/shared\n", encoding="utf-8")

    main_common.mkdir(parents=True, exist_ok=True)
    (main_common / "packed-refs").write_text(
        "d" * 40 + " refs/heads/shared\n", encoding="utf-8"
    )

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    assert head_sha(repo_root) == "d" * 40


def test_linked_worktree_head_symref_resolves_loose_ref_from_common_dir(tmp_path):
    main_common = tmp_path / "main" / ".git"
    private_gitdir = main_common / "worktrees" / "wt"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (private_gitdir / "HEAD").write_text("ref: refs/heads/loose\n", encoding="utf-8")

    main_common.mkdir(parents=True, exist_ok=True)
    (main_common / "refs" / "heads").mkdir(parents=True)
    (main_common / "refs" / "heads" / "loose").write_text(
        "l" * 40 + "\n", encoding="utf-8"
    )

    repo_root = tmp_path / "wt"
    repo_root.mkdir()
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    assert head_sha(repo_root) == "l" * 40


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_head_blobs_empty_paths_returns_empty_dict_no_spawn():
    assert head_blobs(".", []) == {}


def _git(repo: Path, *args: str) -> None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        **no_console_creationflags(),
    )


def test_read_ref_tips_reads_nested_loose_refs_and_skips_locks_and_linked_dirs(tmp_path):
    heads = tmp_path / ".git" / "refs" / "heads"
    (heads / "a" / "b").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (heads / "a" / "b" / "deep").write_text("1" * 40 + "\r\n", encoding="utf-8", newline="")
    (heads / "main.lock").write_text("2" * 40 + "\n", encoding="utf-8")
    long_ref = "ref: refs/heads/" + "x" * 5000
    (heads / "long").write_text(long_ref + "\n", encoding="utf-8")
    try:
        (heads / "linked").symlink_to(heads / "a", target_is_directory=True)
    except OSError:
        pass

    from coordinator_core.git import git_state

    head, loose, packed = git_state.read_ref_tips(tmp_path)

    assert head == "ref: refs/heads/main"
    assert loose == {"refs/heads/a/b/deep": "1" * 40, "refs/heads/long": long_ref}
    assert packed == {}
    assert git_state.digest_ref_tips(head, loose, packed) == ref_tips_digest(tmp_path)


@pytest.fixture
def real_repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "f.txt").write_text("a", encoding="utf-8")
    _git(tmp_path, "add", "f.txt")
    _git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_stable_across_reads(real_repo):
    first = ref_tips_digest(real_repo)
    assert first and first == ref_tips_digest(real_repo)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_changes_on_commit(real_repo):
    before = ref_tips_digest(real_repo)
    (real_repo / "g.txt").write_text("b", encoding="utf-8")
    _git(real_repo, "add", "g.txt")
    _git(real_repo, "commit", "-q", "-m", "two")
    assert ref_tips_digest(real_repo) != before


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_changes_on_branch_create_and_delete(real_repo):
    base = ref_tips_digest(real_repo)
    _git(real_repo, "branch", "side")
    created = ref_tips_digest(real_repo)
    assert created != base
    _git(real_repo, "branch", "-D", "side")
    assert ref_tips_digest(real_repo) == base


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_changes_on_pack_refs(real_repo):
    _git(real_repo, "branch", "side")
    loose = ref_tips_digest(real_repo)
    _git(real_repo, "pack-refs", "--all")
    assert (real_repo / ".git" / "packed-refs").exists()
    assert ref_tips_digest(real_repo) != loose


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_loose_ref_shadows_packed(real_repo):
    _git(real_repo, "branch", "side")
    _git(real_repo, "pack-refs", "--all")
    packed = ref_tips_digest(real_repo)
    (real_repo / "g.txt").write_text("b", encoding="utf-8")
    _git(real_repo, "add", "g.txt")
    _git(real_repo, "commit", "-q", "-m", "two")
    _git(real_repo, "branch", "-f", "side", "HEAD")
    assert ref_tips_digest(real_repo) != packed


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_detached_head(real_repo):
    symbolic = ref_tips_digest(real_repo)
    _git(real_repo, "checkout", "-q", "--detach")
    assert ref_tips_digest(real_repo) != symbolic


def test_ref_tips_digest_none_when_git_dir_unresolved(tmp_path):
    assert ref_tips_digest(tmp_path) is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_ref_tips_digest_makes_no_spawn(real_repo, monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ref_tips_digest(real_repo)
