
import os
import subprocess
import time

import pytest

from coordinator_core.git import index_write
from coordinator_core.testing import git_setup
from coordinator_core.git.git_objects import write_object
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


_NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(repo, *args, check: bool = True):
    return git_setup.real_git(
        ["git", *args], reason="git's own index bytes are under test", cwd=str(repo), capture_output=True, text=True, check=check, **_NOWIN
    )


def _repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "work/idx")
    _git(repo, "config", "user.email", "t@local")
    _git(repo, "config", "user.name", "t")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _status(repo):
    return _git(repo, "status", "--porcelain").stdout


def test_spliced_new_file_reads_staged_to_real_git(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "added.txt").write_text("new content\n", encoding="utf-8", newline="\n")

    sha = write_object(repo / ".git", b"blob", b"new content\n")
    index_write.splice_index(repo, {"added.txt": (0o100644, sha)})

    status = _status(repo)
    assert status.strip() == "A  added.txt", status
    _git(repo, "fsck", "--strict")


def test_nested_batch_splice_reads_clean_and_a_blob_mismatch_still_reads_modified(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "state" / "h").mkdir(parents=True)
    updates = {}
    for i in range(20):
        body = f"body {i}\n".encode()
        (repo / "state" / "h" / f"b{i:02d}.md").write_bytes(body)
        updates[f"state/h/b{i:02d}.md"] = (0o100644, write_object(repo / ".git", b"blob", body))
    stale = write_object(repo / ".git", b"blob", b"not what is on disk\n")
    updates["state/h/b07.md"] = (0o100644, stale)

    index_write.splice_index(repo, updates)

    lines: dict = {}
    for ln in _status(repo).splitlines():
        lines.setdefault(ln[:2], []).append(ln[3:])
    assert lines.pop("AM") == ["state/h/b07.md"]
    assert sorted(lines.pop("A ")) == [f"state/h/b{i:02d}.md" for i in range(20) if i != 7]
    assert not lines


def test_untouched_entries_survive_verbatim(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "added.txt").write_text("x\n", encoding="utf-8", newline="\n")

    sha = write_object(repo / ".git", b"blob", b"x\n")
    index_write.splice_index(repo, {"added.txt": (0o100644, sha)})

    status = _status(repo)
    assert "seed.txt" not in status, status


def test_commit_then_splice_leaves_a_clean_tree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "landed.txt").write_text("landed\n", encoding="utf-8", newline="\n")
    blob = write_object(repo / ".git", b"blob", b"landed\n")

    index_write.splice_index(repo, {"landed.txt": (0o100644, blob)})
    _git(repo, "commit", "-q", "-m", "landed")

    assert _status(repo).strip() == "", _status(repo)
    show = _git(repo, "show", "HEAD:landed.txt").stdout
    assert show == "landed\n", show


def test_absent_sentinel_stages_a_deletion(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "seed.txt").unlink()
    index_write.splice_index(repo, {"seed.txt": index_write.ABSENT})
    assert _status(repo).strip() == "D  seed.txt", _status(repo)


def test_lock_is_refused_never_stolen(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".git" / "index.lock").write_bytes(b"partial index bytes")
    with pytest.raises(index_write.IndexWriteLockBusy):
        index_write.splice_index(repo, {"seed.txt": index_write.ABSENT})


def test_orphaned_stale_lock_is_reaped_before_the_splice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setenv("COORDINATOR_LOCK_REAP_NO_SLEEP", "1")
    monkeypatch.chdir(repo)
    (repo / "seed.txt").unlink()
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(b"")
    stale = time.time() - 300
    os.utime(lock, (stale, stale))

    index_write.splice_index(repo, {"seed.txt": index_write.ABSENT})

    assert not lock.exists()
    assert _status(repo).strip() == "D  seed.txt", _status(repo)


def test_absolute_key_refused_before_writing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = (repo / ".git" / "index").read_bytes()
    abs_key = str(repo / "seed.txt")

    with pytest.raises(index_write.IndexWriteError):
        index_write.splice_index(repo, {abs_key: index_write.ABSENT})

    after = (repo / ".git" / "index").read_bytes()
    assert after == before


def test_drive_letter_key_refused_before_writing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = (repo / ".git" / "index").read_bytes()
    drive_key = "C:/agent-klabauter/seed.txt"

    with pytest.raises(index_write.IndexWriteError):
        index_write.splice_index(repo, {drive_key: index_write.ABSENT})

    after = (repo / ".git" / "index").read_bytes()
    assert after == before


def test_scale_the_splice_does_not_rewrite_untouched_entries(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for i in range(300):
        (repo / f"f{i:04d}.txt").write_text(f"{i}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bulk")

    before = (repo / ".git" / "index").read_bytes()
    (repo / "one_more.txt").write_text("one\n", encoding="utf-8", newline="\n")
    sha = write_object(repo / ".git", b"blob", b"one\n")
    index_write.splice_index(repo, {"one_more.txt": (0o100644, sha)})

    assert _status(repo).strip() == "A  one_more.txt", _status(repo)
    after = (repo / ".git" / "index").read_bytes()
    assert len(after) > len(before) - 64
    _git(repo, "fsck", "--strict")


def test_the_index_read_happens_under_the_lock(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    lock_path = repo / ".git" / "index.lock"
    (repo / "ours.txt").write_text("ours\n", encoding="utf-8", newline="\n")
    (repo / "peer.txt").write_text("peer\n", encoding="utf-8", newline="\n")

    real_read_bytes = type(repo).read_bytes
    observed = {}

    def watch(self):
        if self.name == "index" and "held" not in observed:
            observed["held"] = lock_path.exists()
            observed["peer_add_rc"] = _git(
                repo, "add", "--", "peer.txt", check=False
            ).returncode
        return real_read_bytes(self)

    blob = write_object(repo / ".git", b"blob", b"ours\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(type(repo), "read_bytes", watch)
        index_write.splice_index(repo, {"ours.txt": (0o100644, blob)})

    assert observed.get("held") is True, (
        "`.git/index` was read with no lock held -- the read-modify-write is "
        "unserialised and a peer commit in that window is lost"
    )
    assert observed["peer_add_rc"] != 0, (
        "real git staged a path while our splice was mid-read; the window "
        "this test exists to close is open"
    )
    assert _status(repo).strip().splitlines()[0] == "A  ours.txt", _status(repo)
    _git(repo, "fsck", "--strict")


def _reference_splice_bytes(raw, replacements) -> bytes:
    """Oracle: parse every entry, splice replacements, sort by name, rehash."""
    import hashlib
    import struct

    count = struct.unpack(">I", raw[8:12])[0]
    offset = 12
    kept = []
    for _ in range(count):
        start = offset
        nul = raw.find(b"\x00", offset + 62)
        name = raw[offset + 62 : nul]
        offset = start + ((62 + len(name) + 8) & ~7)
        kept.append((name, raw[start:offset]))
    out, seen = [], set()
    for name, blob in kept:
        if name in replacements:
            seen.add(name)
            if replacements[name] is not None:
                out.append((name, replacements[name]))
            continue
        out.append((name, blob))
    for name, blob in replacements.items():
        if name not in seen and blob is not None:
            out.append((name, blob))
    out.sort(key=lambda p: p[0])
    body = struct.pack(">4sII", b"DIRC", 2, len(out)) + b"".join(b for _, b in out)
    return body + hashlib.sha1(body).digest()


def test_splice_is_byte_identical_to_the_reference_algorithm(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for d in range(20):
        (repo / f"d{d:02d}").mkdir()
        for i in range(100):
            (repo / f"d{d:02d}" / f"f{i:03d}.txt").write_text(
                f"{d}-{i}\n", encoding="utf-8", newline="\n"
            )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bulk")
    (repo / "000-first.txt").write_text("a\n", encoding="utf-8", newline="\n")
    (repo / "zzz-last.txt").write_text("z\n", encoding="utf-8", newline="\n")
    (repo / "d05" / "f050.txt").write_text("changed\n", encoding="utf-8", newline="\n")
    (repo / "d05" / "f050b.txt").write_text("ins\n", encoding="utf-8", newline="\n")
    (repo / "d10" / "f010.txt").unlink()

    def sha(text) -> str:
        return write_object(repo / ".git", b"blob", text)

    updates = {
        "000-first.txt": (0o100644, sha(b"a\n")),
        "zzz-last.txt": (0o100644, sha(b"z\n")),
        "d05/f050.txt": (0o100644, sha(b"changed\n")),
        "d05/f050b.txt": (0o100644, sha(b"ins\n")),
        "d10/f010.txt": index_write.ABSENT,
        "d19/f099.txt": index_write.ABSENT,
        "missing/never.txt": index_write.ABSENT,
    }
    index_path = repo / ".git" / "index"
    before = index_path.read_bytes()

    replacements = {}
    for path, value in updates.items():
        key = path.encode()
        if value is index_write.ABSENT:
            replacements[key] = None
        else:
            replacements[key] = index_write._build_entry(
                key, value[0], value[1], (repo / path).stat()
            )
    expected = _reference_splice_bytes(before, replacements)

    index_write.splice_index(repo, updates)
    assert index_path.read_bytes() == expected
    _git(repo, "fsck", "--strict")
    status = _status(repo)
    assert "d10/f010.txt" in status and "000-first.txt" in status, status


def test_missing_key_absent_keeps_the_entry_block_verbatim(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    index_path = repo / ".git" / "index"
    before = index_path.read_bytes()
    index_write.splice_index(repo, {"nope.txt": index_write.ABSENT})
    after = index_path.read_bytes()
    assert after[:12] == before[:12]
    count = int.from_bytes(before[8:12], "big")
    _, body_end = index_write._walk_entries(before, count)
    assert after[12:-20] == before[12:body_end]
    assert _status(repo).strip() == ""


def test_splice_index_refuses_dotgit_component(tmp_path: Path) -> None:
    import pytest
    from coordinator_core.git import index_write

    for name in (".git/coordinator-sessions/s/review-targets.txt", "a/.GIT/x", "a\\.git\\x"):
        with pytest.raises(index_write.DotGitPathRefused):
            index_write.splice_index(tmp_path, {name: index_write.ABSENT})


def test_stat_fallback_splices_a_path_whose_worktree_file_is_gone(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "kept.txt").write_bytes(b"kept\n")
    kept = write_object(repo / ".git", b"blob", b"kept\n")
    gone = write_object(repo / ".git", b"blob", b"gone\n")
    updates = {"kept.txt": (0o100644, kept), "gone.txt": (0o100644, gone)}
    with pytest.raises(index_write.IndexWriteError, match="cannot stat"):
        index_write.splice_index(repo, updates)
    index_write.splice_index(repo, updates, stat_fallback=True)
    staged = _git(repo, "ls-files", "-s").stdout
    assert gone in staged and kept in staged


def _conflicted_repo(tmp_path):
    repo = _repo(tmp_path)
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "side")
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("side\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "side")
    _git(repo, "checkout", "-q", "work/idx")
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("main\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "main")
    assert _git(repo, "merge", "side", check=False).returncode != 0
    return repo


def test_collapse_unmerged_resolves_named_path_and_refuses_the_rest(tmp_path: Path) -> None:
    repo = _conflicted_repo(tmp_path)
    (repo / "a.txt").write_text("resolved\n", encoding="utf-8", newline="\n")
    sha = write_object(repo / ".git", b"blob", b"resolved\n")
    before = (repo / ".git" / "index").read_bytes()

    with pytest.raises(index_write.IndexWriteError, match="unmerged"):
        index_write.splice_index(repo, {"a.txt": (0o100644, sha)}, collapse_unmerged={"a.txt"})
    assert (repo / ".git" / "index").read_bytes() == before
    with pytest.raises(index_write.IndexWriteError, match="unmerged"):
        index_write.splice_index(repo, {"a.txt": (0o100644, sha)})

    (repo / "b.txt").write_text("resolved-b\n", encoding="utf-8", newline="\n")
    sha_b = write_object(repo / ".git", b"blob", b"resolved-b\n")
    with pytest.raises(index_write.IndexWriteError, match="no update"):
        index_write.splice_index(
            repo, {"a.txt": (0o100644, sha)}, collapse_unmerged={"a.txt", "b.txt"}
        )

    index_write.splice_index(
        repo,
        {"a.txt": (0o100644, sha), "b.txt": (0o100644, sha_b)},
        collapse_unmerged={"a.txt", "b.txt"},
    )
    staged = _git(repo, "ls-files", "-s").stdout
    assert staged.count("a.txt") == 1 and staged.count("b.txt") == 1
    assert "\t" in staged and all(line.split()[2] == "0" for line in staged.splitlines())
    assert _git(repo, "diff", "--cached", "--name-only", "--diff-filter=U").stdout == ""
    _git(repo, "fsck", "--strict")


def test_collapse_unmerged_leaves_other_conflicts_refused(tmp_path: Path) -> None:
    repo = _conflicted_repo(tmp_path)
    (repo / "a.txt").write_text("resolved\n", encoding="utf-8", newline="\n")
    sha = write_object(repo / ".git", b"blob", b"resolved\n")
    with pytest.raises(index_write.IndexWriteError, match="unmerged"):
        index_write.splice_index(repo, {"a.txt": (0o100644, sha)}, collapse_unmerged={"a.txt"})


def _spliced_batch(repo: Path, n: int) -> dict:
    (repo / "state").mkdir()
    updates = {}
    for i in range(n):
        body = f"body {i}\n".encode()
        (repo / "state" / f"b{i:04d}.md").write_bytes(body)
        updates[f"state/b{i:04d}.md"] = (0o100644, write_object(repo / ".git", b"blob", body))
    return updates


def test_scale_809_trusted_updates_walk_once_skip_rehash_and_bound_name_decodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    updates = _spliced_batch(repo, 809)
    index_write.splice_index(repo, updates)
    trusted = {}
    for rel in updates:
        st = (repo / rel).stat()
        trusted[rel] = (st.st_size, st.st_mtime_ns)

    walks, rehashes, names = [], [], []
    real_walk, real_match, real_name = (
        index_write._walk_entries, index_write._worktree_matches_blob, index_write._entry_name,
    )
    monkeypatch.setattr(
        index_write, "_walk_entries", lambda *a, **k: (walks.append(1), real_walk(*a, **k))[1]
    )
    monkeypatch.setattr(
        index_write, "_worktree_matches_blob",
        lambda *a, **k: (rehashes.append(1), real_match(*a, **k))[1],
    )
    monkeypatch.setattr(
        index_write, "_entry_name", lambda *a, **k: (names.append(1), real_name(*a, **k))[1]
    )

    index_write.prepare_splice(repo, updates, trusted_stats=trusted).publish()

    assert len(walks) == 1
    assert rehashes == []
    entries = 810
    assert len(names) < len(updates) * 2 * entries.bit_length()
    assert _status(repo).count("A  state/") == 809


def test_trusted_stat_that_no_longer_matches_runs_the_blob_check(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    updates = _spliced_batch(repo, 3)
    rel = "state/b0001.md"
    st = (repo / rel).stat()
    stale_trust = {rel: (st.st_size, st.st_mtime_ns + 1)}
    (repo / rel).write_bytes(b"peer edit after the caller hashed\n")

    index_write.prepare_splice(repo, updates, trusted_stats=stale_trust).publish()

    assert f"AM {rel}" in _status(repo)
