"""shell_edit_window: what a shell call changed is credited once, and only when no other writer can own it."""

from __future__ import annotations

import os
import struct
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.ops.dispatch_emit import own_edit_journal, run_token, run_write_prints, shell_edit_window as sew
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

A, B = "runA", "runB"
BASE = b"one\ntwo\nthree\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    for sub in (".git/objects", ".git/refs", "src", "state"):
        (root / sub).mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / "src" / "a.py").write_bytes(BASE)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(run_token, "live_records", lambda r: iter([{"run_id": A}, {"run_id": B}]))
    return root


def _open(root: Path, command: str, call: str = "t1", run: str = A, agent: str = "a1") -> None:
    sew.open_window(root, run, agent, call, command, str(root))


def _apply(outcome: sew.Outcome, run: str, root: Path) -> None:
    for e in outcome.entries:
        own_edit_journal.append(record_dir(root, run), outcome.path, e["kind"], e["old"], e["new"], run_id=run)


def _replayed(root: Path, before: bytes | None, run: str = A, path: str = "src/a.py") -> bytes | None:
    return own_edit_journal.replay(before, own_edit_journal.entries(record_dir(root, run)).get(path, []))


def _index(root: Path, rel: str) -> None:
    """A version-2 index holding `rel` as it is on disk now."""
    data, st = (root / rel).read_bytes(), os.stat(root / rel)
    sha = git_objects.write_object(root / ".git", b"blob", data)
    sec, nsec = divmod(st.st_mtime_ns, 1_000_000_000)
    name = rel.encode()
    entry = struct.pack(">10I", 0, 0, sec, nsec, 0, 0, 0o100644, 0, 0, len(data))
    entry += bytes.fromhex(sha) + struct.pack(">H", len(name)) + name
    entry += b"\0" * (8 - len(entry) % 8)
    (root / ".git" / "index").write_bytes(b"DIRC" + struct.pack(">II", 2, 1) + entry + b"\0" * 20)


@pytest.mark.parametrize("command", [
    "cat > src/a.py <<'EOF'\nx\nEOF",
    "python -c \"open('src/a.py','w')\"",
    "sed -i s/two/2/ src/a.py",
    "sed -i s/two/2/ src/a.py && false",
])
def test_a_named_change_is_credited_and_replays(repo: Path, command: str) -> None:
    _open(repo, command)
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")

    [out] = sew.close_window(repo, A, "a1", "t1")
    _apply(out, A, repo)

    assert (out.path, out.credited) == ("src/a.py", True)
    assert _replayed(repo, BASE) == b"one\n2\nthree\n"


@pytest.mark.parametrize("command, credited", [("cat src/a.py", False), ("cat src/a.py > src/b.py", True)])
def test_a_reader_is_never_credited_with_a_change_to_a_file_it_names(
    repo: Path, command: str, credited: bool
) -> None:
    _open(repo, command)
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")

    outcomes = sew.close_window(repo, A, "a1", "t1")

    assert [o.path for o in outcomes if o.credited] == (["src/a.py"] if credited else [])


@pytest.mark.parametrize("command", [
    "cat > notes.txt <<'EOF'\nx\nEOF\npython tool.py",
    "cat <<'EOF' > notes.txt && python tool.py\nx\nEOF",
    "find . -name '*.py' -exec sed -i s/two/2/ {} +",
    "cp other.py src",
    "mv other.py src",
    "sed -i s/two/2/ src/*.py",
    "sed -i s/two/2/ \"$TARGET\"",
    "echo x > $TARGET",
    "sed -i s/two/2/ src/a.py & python tool.py",
])
def test_a_command_that_writes_unnamed_files_is_swept(command: str) -> None:
    assert sew._opaque(command)


def test_a_concurrent_reader_does_not_contest_a_change(repo: Path) -> None:
    _open(repo, "sed -i s/two/2/ src/a.py")
    _open(repo, "cat src/a.py", "t2", B, "b1")
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")

    [out] = sew.close_window(repo, A, "a1", "t1")

    assert out.credited


def test_an_unnamed_clean_file_gets_its_before_image_from_the_index(repo: Path) -> None:
    _index(repo, "src/a.py")
    _open(repo, "python tool.py")
    (repo / "src" / "a.py").write_bytes(b"one\nchanged here\nthree\n")

    [out] = sew.close_window(repo, A, "a1", "t1")
    _apply(out, A, repo)

    assert out.credited and _replayed(repo, BASE) == b"one\nchanged here\nthree\n"


def test_an_unnamed_file_with_no_clean_proof_is_a_miss(repo: Path) -> None:
    _open(repo, "python tool.py")
    (repo / "src" / "a.py").write_bytes(b"changed altogether\n")

    [out] = sew.close_window(repo, A, "a1", "t1")

    assert (out.credited, out.reason, out.entries) == (False, "before image unknown", [])
    assert out.after_sha


def test_new_deleted_and_binary_files(repo: Path) -> None:
    (repo / "src" / "gone.py").write_bytes(b"x\n")
    (repo / "src" / "b.bin").write_bytes(b"\x00")
    _open(repo, "rm src/gone.py; touch src/new.py; cp x src/b.bin")
    (repo / "src" / "gone.py").unlink()
    (repo / "src" / "new.py").write_bytes(b"fresh\n")
    (repo / "src" / "b.bin").write_bytes(b"\xff\xfe\x00")

    outs = {o.path: o for o in sew.close_window(repo, A, "a1", "t1")}

    assert (outs["src/gone.py"].after_sha, outs["src/gone.py"].entries) == (None, [])
    assert outs["src/b.bin"].credited and outs["src/b.bin"].entries == [] and outs["src/b.bin"].after_sha
    assert [(e["kind"], e["new"]) for e in outs["src/new.py"].entries] == [("write", "fresh\n")]


def test_crlf_replays_in_lf(repo: Path) -> None:
    (repo / "src" / "a.py").write_bytes(b"one\r\ntwo\r\n")
    _open(repo, "sed -i s/two/2/ src/a.py")
    (repo / "src" / "a.py").write_bytes(b"one\r\n2\r\n")

    [out] = sew.close_window(repo, A, "a1", "t1")
    _apply(out, A, repo)

    assert _replayed(repo, b"one\r\ntwo\r\n") == b"one\n2\n"


@pytest.mark.parametrize("peer", ["print", "named window"])
def test_an_overlapping_named_writer_makes_a_miss(repo: Path, peer: str) -> None:
    _open(repo, "sed -i s/two/2/ src/a.py")
    if peer == "print":
        run_write_prints.record(repo, B, ["src/a.py"])
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")
    if peer == "print":
        run_write_prints.record(repo, B, ["src/a.py"])
    else:
        _open(repo, "sed -i s/one/1/ src/a.py", "t2", B, "b1")
        (repo / "src" / "a.py").write_bytes(b"1\n2\nthree\n")

    [out] = sew.close_window(repo, A, "a1", "t1")

    assert (out.credited, out.entries) == (False, [])


def test_two_overlapping_opaque_windows_that_name_nothing_are_both_misses(repo: Path) -> None:
    _index(repo, "src/a.py")
    _open(repo, "python one.py")
    _open(repo, "python two.py", "t2", B, "b1")
    (repo / "src" / "a.py").write_bytes(b"whose is this\n")

    [first] = sew.close_window(repo, A, "a1", "t1")
    [second] = sew.close_window(repo, B, "b1", "t2")

    assert not first.credited and not second.credited


def test_a_background_command_stays_open_until_the_final_settle(repo: Path) -> None:
    _open(repo, "sed -i s/two/2/ src/a.py")
    assert sew.close_window(repo, A, "a1", "t1", still_running=True) == []
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")
    [first] = sew.settle_windows(repo, A, "a1")
    _apply(first, A, repo)
    (repo / "src" / "a.py").write_bytes(b"one\n2\n3\n")
    [second] = sew.settle_windows(repo, A, "a1", final=True)
    _apply(second, A, repo)

    assert _replayed(repo, BASE) == b"one\n2\n3\n"
    assert sew.settle_windows(repo, A, "a1") == []


def test_an_edit_call_and_two_overlapping_windows_of_one_run_journal_each_change_once(repo: Path) -> None:
    _open(repo, "sed -i s/two/2/ src/a.py")
    _open(repo, "sed -i s/three/3/ src/a.py", "t2")
    own_edit_journal.append(record_dir(repo, A), "src/a.py", "edit", "one\n", "one\nplus\n", run_id=A)
    (repo / "src" / "a.py").write_bytes(b"one\nplus\n2\n3\n")

    for call in ("t1", "t2"):
        for out in sew.close_window(repo, A, "a1", call):
            _apply(out, A, repo)

    assert _replayed(repo, BASE) == b"one\nplus\n2\n3\n"


@pytest.mark.parametrize("journaled", [False, True])
def test_filling_an_empty_file_is_journaled_or_left_a_miss(repo: Path, journaled: bool) -> None:
    (repo / "src" / "a.py").write_bytes(b"")
    if journaled:
        own_edit_journal.append(record_dir(repo, A), "src/a.py", "edit", "one\n", "", run_id=A)
    _open(repo, "cp x src/a.py")
    (repo / "src" / "a.py").write_bytes(b"filled\n")

    [out] = sew.close_window(repo, A, "a1", "t1")

    if journaled:
        # a `write` is only valid as a path's first entry, so nothing replayable can be appended
        assert (out.credited, out.entries, out.reason) == (False, [], "empty before image")
    else:
        _apply(out, A, repo)
        assert out.credited and _replayed(repo, b"") == b"filled\n"


def test_an_ignored_new_file_is_skipped_without_a_whole_index_parse(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state

    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    monkeypatch.setattr(git_state, "read_index_paths", lambda r: pytest.fail("parsed the whole index"))
    _open(repo, "python tool.py")
    (repo / "src" / "run.log").write_bytes(b"noise\n")

    assert sew.close_window(repo, A, "a1", "t1") == []


@pytest.mark.parametrize("peer_command, credited", [
    ("sed -i s/absent/x/ src/a.py", True),
    ("cat > src/a.py <<'EOF'\nmine\nEOF", False),
])
def test_a_proven_change_loses_only_to_a_peer_proven_for_the_same_bytes(
    repo: Path, peer_command: str, credited: bool
) -> None:
    _open(repo, "cat > src/a.py <<'EOF'\nmine\nEOF")
    _open(repo, peer_command, "t2", B, "b1")
    (repo / "src" / "a.py").write_bytes(b"mine\n")

    [out] = sew.close_window(repo, A, "a1", "t1")

    assert (out.credited, out.contender) == (credited, "")


@pytest.mark.parametrize("peer_saw_it", [True, False])
def test_a_named_file_an_opaque_peer_already_saw_change_is_a_miss(repo: Path, peer_saw_it: bool) -> None:
    _index(repo, "src/a.py")
    _open(repo, "python tool.py")
    _open(repo, "sed -i s/absent/x/ src/a.py", "t2", B, "b1")
    if not peer_saw_it:
        sew.close_window(repo, A, "a1", "t1")
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")
    if peer_saw_it:
        [first] = sew.close_window(repo, A, "a1", "t1")
        assert not first.credited

    [second] = sew.close_window(repo, B, "b1", "t2")

    assert second.credited is not peer_saw_it


def test_a_closed_peer_outlives_its_ttl_while_an_older_window_is_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _index(repo, "src/a.py")
    _open(repo, "python one.py")
    _open(repo, "python two.py", "t2", B, "b1")
    (repo / "src" / "a.py").write_bytes(b"whose is this\n")
    sew.close_window(repo, B, "b1", "t2")
    later = sew.time.time() + sew.CLOSED_TTL_S + 60
    monkeypatch.setattr(sew.time, "time", lambda: later)

    [out] = sew.close_window(repo, A, "a1", "t1")

    assert not out.credited


@pytest.mark.parametrize("tracked", [True, False])
def test_a_recreated_file_keeps_its_journal_replayable(repo: Path, tracked: bool) -> None:
    head = BASE if tracked else None
    if tracked:
        _index(repo, "src/a.py")
        own_edit_journal.append(record_dir(repo, A), "src/a.py", "edit", "two\n", "2\n", run_id=A)
    else:
        own_edit_journal.append(record_dir(repo, A), "src/a.py", "write", "", "first\n", run_id=A)
    (repo / "src" / "a.py").unlink()
    _open(repo, "cp x src/a.py")
    (repo / "src" / "a.py").write_bytes(b"again\n")

    [out] = sew.close_window(repo, A, "a1", "t1")
    _apply(out, A, repo)

    assert out.credited and _replayed(repo, head) == b"again\n"


def test_no_process_is_started(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    _open(repo, "python tool.py")
    sew.close_window(repo, A, "a1", "t1")


@pytest.mark.parametrize("own_post", [True, False])
def test_a_named_call_window_is_proven_only_when_its_own_close_settles_it(repo: Path, own_post: bool) -> None:
    _open(repo, "python tool.py", "t2", B, "b1")
    sew.open_window(repo, A, "a1", "n1", "", str(repo), files=["src/a.py"])
    (repo / "src" / "a.py").write_bytes(b"one\n2\nthree\n")

    if own_post:
        [out] = sew.close_window(repo, A, "a1", "n1")
    else:
        [out] = sew.settle_windows(repo, A, "a1")

    assert (out.credited, out.contender) == ((True, "") if own_post else (False, B))


@pytest.mark.parametrize("command, body, credited", [
    ("sed -i s/absent/x/ src/a.py", b"one\n2\nthree\n", False),
    ("cat > src/a.py <<'EOF'\nmine\nEOF", b"mine\n", True),
    ("cat > src/a.py <<'EOF'\nmine\nEOF", b"not mine\n", False),
])
def test_a_named_window_closing_under_an_open_opaque_peer(
    repo: Path, command: str, body: bytes, credited: bool
) -> None:
    _index(repo, "src/a.py")
    _open(repo, "python tool.py")
    _open(repo, command, "t2", B, "b1")
    (repo / "src" / "a.py").write_bytes(body)

    [second] = sew.close_window(repo, B, "b1", "t2")
    [first] = sew.close_window(repo, A, "a1", "t1")

    assert (second.credited, first.credited) == (credited, False)


def test_several_new_files_share_one_ignore_reader(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import ignore_match

    built = []

    class Counted(ignore_match.IgnoreMatcher):
        def __init__(self, *args, **kwargs) -> None:
            built.append(args)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ignore_match, "IgnoreMatcher", Counted)
    _open(repo, "python tool.py")
    for name in ("x.py", "y.py", "z.py"):
        (repo / "src" / name).write_bytes(b"n\n")

    outcomes = sew.close_window(repo, A, "a1", "t1")

    assert len(outcomes) == 3 and len(built) == 1


def test_a_window_never_reads_the_sweep_of_another_open_one(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each sweep holds every file of the tree, so reading the peers' would make a call cost their number."""
    for n in range(3):
        _open(repo, "python tool.py", call=f"p{n}", run=B, agent=f"b{n}")
    read = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (read.append(self.name), real(self, *a, **k))[1])
    _open(repo, "python tool.py")
    sew.close_window(repo, A, "a1", "t1")

    assert len([name for name in read if name.endswith(sew.STATS_SUFFIX)]) == 1
    folder = sew._checkout_dir(repo)
    assert all('"stats"' not in real(p, encoding="utf-8") for p in folder.glob("*.json"))


def test_an_empty_sweep_is_not_a_lost_one(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = sew._checkout_dir(repo) / "w.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    sew._write_stats(target, {})
    assert sew._read_stats(target) == {}
    sew._write_stats(target, None)
    assert sew._read_stats(target) is None


def test_a_window_that_cannot_be_recorded_leaves_no_sweep(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*args) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(sew, "_write_record", full)
    _open(repo, "python tool.py")

    assert list(sew._checkout_dir(repo).glob("*" + sew.STATS_SUFFIX)) == []


def test_a_lost_sweep_reports_no_file_as_new(repo: Path) -> None:
    _open(repo, "python tool.py")
    for kept in sew._checkout_dir(repo).glob("*" + sew.STATS_SUFFIX):
        kept.unlink()

    assert sew.close_window(repo, A, "a1", "t1") == []


def test_words_that_name_no_file_are_dropped_without_resolving_them(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every word of a script the command starts is looked at before the guard answers, so each must cost next to nothing."""
    (repo / "sub").mkdir()
    (repo / "sub" / "there.py").write_text("x\n", encoding="utf-8")
    outside = repo.parent / "outside.py"
    outside.write_text("x\n", encoding="utf-8")
    kept = ["sub/there.py", "sub/new.py", "nowhere/../sub/there.py", str(repo / "sub" / "there.py").replace("\\", "/")]
    words = kept + [str(outside).replace("\\", "/"), "new.py", "gone/new.py"] + [f"os.path{i}.join" for i in range(400)]
    asked: list = []
    real = sew._rel
    monkeypatch.setattr(sew, "_rel", lambda root, token, cwd: asked.append(token) or real(root, token, cwd))

    found = sew._literals(repo, " ".join(words), str(repo))
    few = len(asked)
    monkeypatch.setattr(sew, "_may_name", lambda *_a: True)

    assert found == sew._literals(repo, " ".join(words), str(repo)) == {"sub/there.py", "sub/new.py"}
    assert few == 5


def test_a_script_of_a_thousand_dotted_words_costs_one_listing_not_a_stat_each(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "real.py").write_text("x\n", encoding="utf-8")
    asked: list = []
    for owner, names in ((os, ("stat", "lstat", "listdir", "scandir")), (os.path, ("isfile", "isdir", "exists", "realpath"))):
        for name in names:
            real = getattr(owner, name)
            monkeypatch.setattr(owner, name, lambda p, *a, _real=real, **k: asked.append(p) or _real(p, *a, **k))
    words = [f"self.attr{i}" for i in range(1000)] + [f"none{i}/file.py" for i in range(200)] + ["real.py"]

    found = sew._literals(repo, " ".join(words), str(repo))

    assert found == {"real.py"}
    assert len(asked) < 40, len(asked)


def test_a_miscased_or_dotted_first_part_is_still_looked_at(repo: Path) -> None:
    (repo / "sub").mkdir()
    (repo / "sub" / "there.py").write_text("x\n", encoding="utf-8")

    for token in ("Sub/there.py", "sub./there.py", "./sub/there.py", "SUB/THERE.PY"):
        kept = sew._may_name(str(repo), token, {})
        assert kept or not os.path.isfile(repo / token), token
        assert kept or token == "sub./there.py" or not os.path.isdir((repo / token).parent), token
    (repo / "real.py").write_text("x\n", encoding="utf-8")
    assert sew._may_name(str(repo), "REAL.PY", {})
