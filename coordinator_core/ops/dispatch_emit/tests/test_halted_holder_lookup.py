"""halted_holder_lookup: path -> runs that may hold it, kept at every marker write, a superset without verdicts."""

import json
import os
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import halted_holder_lookup as lookup
from coordinator_core.ops.dispatch_emit import halted_run, kept_work, run_write_prints
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx


_START_REBUILD = lookup._start_rebuild


@pytest.fixture(autouse=True)
def _no_background_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "_start_rebuild", lambda root: None)


def _home(root: Path, run: str) -> Path:
    home = root / "state" / "warp" / run
    home.mkdir(parents=True, exist_ok=True)
    return home


def _declare(root: Path, run: str, *paths: str) -> None:
    (_home(root, run) / "manifest.json").write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


def _halt(root: Path, run: str, *paths: str, status: str = "halted") -> Path:
    _declare(root, run, *paths)
    return halted_run._write(_home(root, run), {"status": status, "sizing_rel": f"state/sizings/{run}.yaml"})


def _ask(root: Path, *paths: str) -> set:
    return set(lookup.candidates(root, paths))


def _age(*files: Path, seconds: float = 60) -> None:
    """Set the times of `files`, and of the files in them, back past the 2 s rule, so their stamps are stored."""
    past = time.time() - seconds
    for file in files:
        for each in (file, *(file.iterdir() if file.is_dir() else ())):
            os.utime(each, (past, past))


def _run_name(tag: str) -> str:
    return f"warp-x-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{tag}"


def _posted_and_aged(root: Path, run: str) -> Path:
    """A posted halted run naming a.py, its dir times set back and the sync stored."""
    lookup.rebuild(root)
    _halt(root, run, "a.py")
    home = _home(root, run)
    _age(home)
    _ask(root, "a.py")
    return home


def _line(path: str) -> str:
    return json.dumps({"path": path, "kind": "write", "old": "", "new": "x", "replace_all": False}) + "\n"


def test_a_journal_line_appended_after_the_post_is_found(tmp_path: Path) -> None:
    run = _run_name("aaaaaa")
    home = _posted_and_aged(tmp_path, run)
    (home / "own-edits.jsonl").write_text(_line("late.py"), encoding="utf-8")
    assert _ask(tmp_path, "late.py") == {run}
    _age(home, home / "own-edits.jsonl")
    _ask(tmp_path, "late.py")
    with open(home / "own-edits.jsonl", "a", encoding="utf-8") as fh:
        fh.write(_line("later.py"))
    assert _ask(tmp_path, "later.py") == {run}


def test_a_line_appended_to_a_lineage_journal_is_found(tmp_path: Path) -> None:
    lookup.rebuild(tmp_path)
    old, run = "warp-x-20260101T000000-aaaaaa", _run_name("bbbbbb")
    prior = _home(tmp_path, old)
    (prior / "own-edits.jsonl").write_text(_line("first.py"), encoding="utf-8")
    _declare(tmp_path, run, "a.py")
    home = _home(tmp_path, run)
    (home / "run.json").write_text(json.dumps({"resumed_from": old}), encoding="utf-8")
    halted_run._write(home, {"status": "halted", "sizing_rel": "state/sizings/x.yaml"})
    _age(home, prior, prior / "own-edits.jsonl")
    assert _ask(tmp_path, "first.py") == {run}
    with open(prior / "own-edits.jsonl", "a", encoding="utf-8") as fh:
        fh.write(_line("lineage.py"))
    assert _ask(tmp_path, "lineage.py") == {run}


def test_a_kept_record_rewritten_after_the_post_is_found(tmp_path: Path) -> None:
    run = _run_name("cccccc")
    home = _posted_and_aged(tmp_path, run)
    kept_work.write(home, {"C1": {"paths": {"one.py": "0" * 40}}}, None)
    assert _ask(tmp_path, "one.py") == {run}
    _age(home)
    _ask(tmp_path, "one.py")
    kept_work.write(home, {"C1": {"paths": {"two.py": "0" * 40}}}, None)
    assert _ask(tmp_path, "two.py") == {run}


def test_an_append_after_the_caller_already_read_the_log_is_found(tmp_path: Path) -> None:
    run = _run_name("dddddd")
    home = _posted_and_aged(tmp_path, run)
    log = home / "print_log.jsonl"
    entry = {"path": "one.py", "sha": "0" * 40, "at": 1.0, "window_start": None}
    log.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    with call_io_scope.call_io_scope():
        run_write_prints.print_log(tmp_path, run)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({**entry, "path": "two.py"}) + "\n")
        assert _ask(tmp_path, "two.py") == {run}


def test_a_second_write_inside_one_clock_tick_is_synced_again(tmp_path: Path) -> None:
    lookup.rebuild(tmp_path)
    run = _run_name("eeeeee")
    _halt(tmp_path, run, "a.py")
    home = _home(tmp_path, run)
    assert _ask(tmp_path, "a.py") == {run}
    before = home.stat()
    (home / "manifest.json").write_text(json.dumps({"review_declared_paths": ["b.py"]}), encoding="utf-8")
    os.utime(home, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _ask(tmp_path, "b.py") == {run}


def test_a_run_with_a_corrupt_journal_stays_in_every_answer(tmp_path: Path) -> None:
    lookup.rebuild(tmp_path)
    run = _run_name("ffffff")
    _declare(tmp_path, run, "a.py")
    (_home(tmp_path, run) / "own-edits.jsonl").write_text("not a journal\n", encoding="utf-8")
    halted_run._write(_home(tmp_path, run), {"status": "halted"})
    assert _ask(tmp_path, "unrelated.py") == {run}


def test_a_scratch_only_halted_run_with_an_index_entry_is_posted_by_rebuild(tmp_path: Path) -> None:
    run = _run_name("abcdef")
    home = tmp_path / "scratch" / "warp" / run
    home.mkdir(parents=True)
    (home / "manifest.json").write_text("{}", encoding="utf-8")  # a record file is what selects scratch
    (home / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    idx.add_run(tmp_path, run, ["only.py"])
    lookup.rebuild(tmp_path)
    assert _ask(tmp_path, "only.py") == {run}
    (home / "manifest.json").write_text(json.dumps({"review_declared_paths": ["more.py"]}), encoding="utf-8")
    assert _ask(tmp_path, "more.py") == {run}


def test_marker_write_posts_and_resume_keeps_the_run_posted(tmp_path: Path) -> None:
    lookup.rebuild(tmp_path)
    _halt(tmp_path, "run-a", "a.py")
    idx.add_run(tmp_path, "run-a", ["only_in_index.py"])
    assert _ask(tmp_path, "a.py") == {"run-a"}
    assert _ask(tmp_path, "only_in_index.py") == {"run-a"}
    assert _ask(tmp_path, "b.py") == set()
    halted_run.mark_resumed(_home(tmp_path, "run-a"))  # takes the index entry away, and with it that path
    assert _ask(tmp_path, "a.py") == {"run-a"}


@pytest.mark.parametrize("status", ["landed", "superseded", "closed", "retracted"])
def test_terminal_status_drops_the_run(tmp_path: Path, status: str) -> None:
    lookup.rebuild(tmp_path)
    _halt(tmp_path, "run-a", "a.py")
    halted_run._write(_home(tmp_path, "run-a"), {"status": status, "sizing_rel": "state/sizings/x.yaml"})
    assert _ask(tmp_path, "a.py") == set()


def test_withheld_directory_covers_a_file_under_it(tmp_path: Path) -> None:
    lookup.rebuild(tmp_path)
    _halt(tmp_path, "run-a", "pkg/sub")
    assert _ask(tmp_path, "pkg/sub/m.py") == {"run-a"}
    assert _ask(tmp_path, "pkg/other.py") == set()


def test_corrupt_marker_is_returned_for_every_path(tmp_path: Path) -> None:
    (_home(tmp_path, "run-bad") / "halted.json").write_text("{not json", encoding="utf-8")
    lookup.rebuild(tmp_path)
    assert _ask(tmp_path, "anything.py") == {"run-bad"}


def test_unreadable_source_keeps_the_run_in_every_answer(tmp_path: Path) -> None:
    (_home(tmp_path, "run-a") / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    (_home(tmp_path, "run-a") / "manifest.json").write_text("[", encoding="utf-8")
    lookup.rebuild(tmp_path)
    assert _ask(tmp_path, "anything.py") == {"run-a"}


def test_missing_sentinel_answers_none_and_asks_for_one_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = []
    monkeypatch.setattr(lookup, "_start_rebuild", started.append)
    _halt(tmp_path, "run-a", "a.py")
    assert lookup.candidates(tmp_path, ["a.py"]) is None
    assert started == [tmp_path]


def _marked(root: Path, run: str, path: str) -> None:
    """A halted run written around `_write`, so only a build can post it."""
    _declare(root, run, path)
    (_home(root, run) / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    _age(_home(root, run))


def test_rebuild_command_posts_markers_written_before_the_lookup(tmp_path: Path) -> None:
    _declare(tmp_path, "run-a", "a.py")
    (_home(tmp_path, "run-a") / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    assert lookup.main(["--rebuild", str(tmp_path)]) == 0
    assert _ask(tmp_path, "a.py") == {"run-a"}


def _state(root: Path) -> Path:
    return root / lookup.LOOKUP_DIR / lookup.STATE_FILE


def _reads(monkeypatch: pytest.MonkeyPatch) -> list:
    read: list = []
    real = lookup._read_run
    monkeypatch.setattr(lookup, "_read_run", lambda root, run, *a: read.append(run) or real(root, run, *a))
    return read


def test_a_marker_git_puts_into_a_known_folder_is_found(tmp_path: Path) -> None:
    home = _home(tmp_path, "run-a")
    time.sleep(2.1)  # past the 2 s rule without `os.utime`, which would refresh the folder time a listing shows
    lookup.rebuild(tmp_path)
    assert _ask(tmp_path, "a.py") == set()
    (home / "manifest.json").write_text(json.dumps({"review_declared_paths": ["a.py"]}), encoding="utf-8")
    (home / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    assert _ask(tmp_path, "a.py") == {"run-a"}


def test_only_changed_runs_are_read_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for run in ("run-a", "run-b"):
        _marked(tmp_path, run, "a.py")
    lookup.rebuild(tmp_path)
    read = _reads(monkeypatch)
    assert _ask(tmp_path, "a.py") == {"run-a", "run-b"} and read == []
    (_home(tmp_path, "run-a") / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    assert _ask(tmp_path, "a.py") == {"run-b"} and set(read) == {"run-a"}


@pytest.mark.parametrize("name", ["manifest.json", "kept.json", "halted.json"])
def test_a_record_rewritten_in_place_is_found(tmp_path: Path, name: str) -> None:
    run = _run_name("a1a1a1")
    home = _posted_and_aged(tmp_path, run)
    kept_work.write(home, {"C1": {"paths": {"one.py": "0" * 40}}}, None)
    _age(home)
    lookup.rebuild(tmp_path)
    body = {
        "manifest.json": {"review_declared_paths": ["new.py"]},
        "kept.json": {"chunks": {"C1": {"paths": {"new.py": "0" * 40}}}},
        "halted.json": {"status": "halted", "run_artifacts": {"withheld": {"new.py": "left in tree"}}},
    }[name]
    with open(home / name, "r+", encoding="utf-8") as fh:
        fh.truncate()
        fh.write(json.dumps(body))
    assert _ask(tmp_path, "new.py") == {run}


def test_an_index_entry_whose_writer_died_or_is_older_is_found(tmp_path: Path) -> None:
    run = _run_name("b1b1b1")
    _posted_and_aged(tmp_path, run)
    idx.add_run(tmp_path / "elsewhere", run, ["late.py"])
    entry = Path(idx.INDEX_DIR) / f"{run}.json"
    (tmp_path / entry).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / entry).write_bytes((tmp_path / "elsewhere" / entry).read_bytes())  # the entry and nothing after it
    assert _ask(tmp_path, "late.py") == {run}


def test_an_old_run_resumed_in_place_is_found(tmp_path: Path) -> None:
    run = "warp-x-20260101T000000-c1c1c1"
    _marked(tmp_path, run, "a.py")
    lookup.rebuild(tmp_path)
    assert _ask(tmp_path, "a.py") == set()  # halted past the token TTL: every full scan skips it
    (_home(tmp_path, run) / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
    assert _ask(tmp_path, "a.py") == {run}


def _entry(**changed: object) -> str:
    return json.dumps({"complete": True, "runs": {"run-a": {"m": [None, None], "f": {}, "p": [], "u": False, **changed}}})


@pytest.mark.parametrize("damage", [
    "gone", "[", '{"complete":true}', '{"complete":true,"runs":{"run-a":7}}', '{"complete":true,"runs":{"run-a":[7,null]}}',
    '{"complete":true,"runs":{"run-a":[["1",2,3],null]}}', '{"complete":true,"runs":{"run-a":[]}}',
    _entry(m=None), _entry(m=[[1, 2], None]), _entry(f=[]), _entry(f={"kept.json": "x"}), _entry(p=None), _entry(p=[3]), _entry(u=0),
])
def test_a_lost_or_broken_state_answers_none_reads_no_run_and_is_built_again_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    _marked(tmp_path, "run-a", "a.py")
    monkeypatch.setattr(lookup, "_start_rebuild", _START_REBUILD)
    monkeypatch.setattr(lookup, "PASS_GAP_SECONDS", 0.0)
    lookup.rebuild(tmp_path)
    for _ in range(2):  # the second time a process that already rebuilt once must do it again
        _state(tmp_path).unlink() if damage == "gone" else _state(tmp_path).write_text(damage, encoding="utf-8")
        callers = []
        real = lookup._read_run
        with monkeypatch.context() as patch:
            patch.setattr(lookup, "_read_run", lambda *a: callers.append(threading.current_thread()) or real(*a))
            assert lookup.candidates(tmp_path, ["a.py"]) is None
            _join_build()
        assert callers and threading.current_thread() not in callers
        assert _ask(tmp_path, "a.py") == {"run-a"}


def _join_build() -> None:
    for thread in threading.enumerate():
        if thread.name == "halted-holder-lookup":
            thread.join(30)


def test_the_build_is_a_background_pass_the_caller_never_waits_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _marked(tmp_path, "run-a", "a.py")
    entered, release, threads = threading.Event(), threading.Event(), []
    real = lookup.build_pass

    def held(root: Path) -> bool:
        threads.append(threading.current_thread())
        entered.set()
        assert release.wait(30)
        return real(root)

    monkeypatch.setattr(lookup, "build_pass", held)
    monkeypatch.setattr(lookup, "_start_rebuild", _START_REBUILD)
    try:
        assert lookup.candidates(tmp_path, ["a.py"]) is None  # answers while the pass is held open
        assert entered.wait(30)
        assert lookup.candidates(tmp_path, ["a.py"]) is None
    finally:
        release.set()
    threads[0].join(30)
    assert len(threads) == 1 and threads[0] is not threading.current_thread()
    assert _ask(tmp_path, "a.py") == {"run-a"}


def _slow_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(1_000_000))
    monkeypatch.setattr(lookup.time, "thread_time", lambda: float(next(clock)))  # each look at the clock costs 1 s


@pytest.mark.parametrize("backlog, expected", [(50, [1, 2, 3]), (0, [1, 2, 3, 4])])  # 0: one more pass checks them all
def test_a_partial_lookup_never_answers_that_nobody_holds_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backlog: int, expected: list,
) -> None:
    monkeypatch.setattr(lookup, "BACKLOG", backlog, raising=False)
    monkeypatch.setattr(lookup, "CHECK_CPU_SECONDS", 1_000_000.0)
    for n in range(4):
        _marked(tmp_path, f"run-{n}", f"{n}.py")
    _slow_clock(monkeypatch)
    known = []
    while not lookup.build_pass(tmp_path, budget=0.5):
        known.append(len(lookup._load(tmp_path)[1]))
        for path in ("0.py", "1.py", "2.py", "3.py", "free.py"):
            assert lookup.candidates(tmp_path, [path]) is None
    assert known == expected  # each pass goes on where the last one stopped
    assert [_ask(tmp_path, f"{n}.py") for n in range(4)] == [{f"run-{n}"} for n in range(4)]


def test_a_built_lookup_too_far_behind_answers_none_until_it_caught_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup.rebuild(tmp_path)
    for n in range(3):
        _marked(tmp_path, f"run-{n}", f"{n}.py")
    with monkeypatch.context() as patch:
        patch.setattr(lookup, "PASS_CPU_SECONDS", 1.5)
        patch.setattr(lookup, "CHECK_CPU_SECONDS", 1000.0)
        _slow_clock(patch)
        assert lookup.candidates(tmp_path, ["2.py"]) is None
    read = _reads(monkeypatch)
    assert lookup.candidates(tmp_path, ["2.py"]) is None and read == []  # no second caller pays
    while not lookup.build_pass(tmp_path):
        pass
    assert _ask(tmp_path, "2.py") == {"run-2"}


def test_two_builds_at_once_lose_no_run(tmp_path: Path) -> None:
    for n in range(12):
        _marked(tmp_path, f"run-{n}", "a.py")
    threads = [threading.Thread(target=lookup.build_pass, args=(tmp_path, None)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _ask(tmp_path, "a.py") == {f"run-{n}" for n in range(12)}


def test_a_check_over_its_limit_answers_none_and_stores_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lookup.rebuild(tmp_path)
    _marked(tmp_path, "run-a", "a.py")
    stored = _state(tmp_path).read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(lookup, "CHECK_CPU_SECONDS", 0.5)
        _slow_clock(patch)
        read = _reads(patch)
        assert lookup.candidates(tmp_path, ["a.py"]) is None
    assert read == [] and _state(tmp_path).read_bytes() == stored
    assert _ask(tmp_path, "a.py") == {"run-a"}
