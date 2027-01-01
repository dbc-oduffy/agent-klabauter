"""The pytest plugin that keeps tests from starting processes: what it answers, what it refuses, how it counts."""

from __future__ import annotations

import io
import multiprocessing
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup, process_starts
from coordinator_core.testing.process_starts import GIT, NOTHING, SCRIPTS, Row

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

THIS = "tests/test_here.py"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """A session of its own whose running test file is `THIS`; the outer session does not see its starts."""

    def make(row: str = "", **options) -> process_starts.Ledger:
        root = tmp_path / "repo"
        (root / process_starts.LIST_PATH).parent.mkdir(parents=True, exist_ok=True)
        (root / process_starts.LIST_PATH).write_text(row and row + "\n", encoding="utf-8")
        made = process_starts.Ledger(root, **options)
        made.file, made.test = THIS, THIS + "::test_it"
        monkeypatch.setattr(process_starts, "_ledger", made)
        return made

    if process_starts._ledger is None:
        pytest.skip("this session does not load the plugin")
    return make


# --- the refusal -----------------------------------------------------------


def _multiprocessing() -> None:
    multiprocessing.get_context("spawn").Process(target=print).start()


@pytest.mark.parametrize(
    "start",
    [
        lambda: subprocess.run([sys.executable, "-V"]),
        lambda: subprocess.Popen("exit 0", shell=True),
        lambda: os.system("exit 0"),
        pytest.param(lambda: os.fork(), marks=pytest.mark.skipif(os.name == "nt", reason="POSIX")),
        pytest.param(
            lambda: os.posix_spawn(sys.executable, ["python", "-V"], {}),
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX"),
        ),
        _multiprocessing,
    ],
    ids=["run", "shell", "system", "fork", "posix_spawn", "multiprocessing"],
)
def test_every_way_to_start_a_process_is_refused(ledger, start) -> None:
    made = ledger()
    with pytest.raises(process_starts.ProcessStartRefused) as refusal:
        start()
    text = str(refusal.value)
    assert f"{THIS}::test_it" in text and process_starts.LIST_PATH in text and process_starts.PAGE in text
    assert made.count(THIS) == 1


def test_a_refusal_the_code_under_test_swallows_fails_the_test_afterwards(ledger) -> None:
    made = ledger()
    try:
        subprocess.run([sys.executable, "-V"])
    except Exception:  # noqa: BLE001
        pass
    with pytest.raises(process_starts.ProcessStartRefused, match="-V"):
        made.fail_swallowed()
    made.fail_swallowed()


@pytest.mark.parametrize(
    "row, slower, allowed",
    [
        (f"{THIS}\t2\tgit\tpython 2", False, 2),
        (f"{THIS}\t2+\tgit\tpython 2", False, 2),
        (f"{THIS}\t2+\tgit\tpython 2", True, None),
        ("tests/\t?", False, None),
        ("other/\t?", False, 0),
        ("tests/\t+", False, 0),
        ("tests/\t+", True, None),
    ],
)
def test_the_row_of_a_file_says_how_many_starts_it_may_make(ledger, row, slower, allowed) -> None:
    made = ledger(row)
    made.slower = slower
    for _ in range(4 if allowed is None else allowed):
        made.start(["prog"])
    if allowed is not None:
        with pytest.raises(process_starts.ProcessStartRefused):
            made.start(["prog"])


def test_below_an_uncounted_folder_only_a_file_git_does_not_track_is_refused(ledger) -> None:
    made = ledger("tests/\t?")
    assert made.list.limit(THIS) is None, "no repository: nobody can tell"
    git_setup.run(["git", "init", "-q", str(made.root)], check=True)
    (made.root / THIS).parent.mkdir()
    (made.root / THIS).write_text("", encoding="utf-8")
    (made.root / "tests" / "test_old.py").write_text("", encoding="utf-8")
    git_setup.run(["git", "add", "tests/test_old.py"], cwd=made.root, check=True)
    listed = process_starts.StartList(made.list.path)
    assert (listed.limit(THIS), listed.limit(THIS, slower=True), listed.limit("tests/test_old.py")) == (0, None, None)


def test_a_start_of_the_session_s_own_guard_counts_against_no_test(ledger, tmp_path) -> None:
    made = ledger()
    guard = compile("import subprocess, sys\nsubprocess.run([sys.executable, '-V'], capture_output=True)", str(tmp_path / "fs_containment.py"), "exec")
    exec(guard, {})
    assert made.count(THIS) == 0 and made.outside == 1


def test_the_list_is_written_as_it_is_read(ledger, tmp_path) -> None:
    text = (
        "# a remark\n" + process_starts._HEADER
        + "b/\t?\nc/\t+\na/test_x.py\t0\tgit+scripts\na/test_y.py\t12+\tnothing\tmeasures git\n"
    )
    path = tmp_path / "list.tsv"
    path.write_text(text, encoding="utf-8")
    listed = process_starts.StartList(path)
    assert listed.rows["a/test_y.py"] == Row(12, NOTHING, "measures git", True)
    listed.write()
    assert path.read_text(encoding="utf-8") == text


# --- git in process --------------------------------------------------------


def test_git_that_a_test_starts_itself_is_answered_in_process(ledger, tmp_path) -> None:
    made = ledger()
    seen = []
    monitored = {"on": True}
    sys.addaudithook(lambda event, args: seen.append(args[1]) if monitored["on"] and event == "subprocess.Popen" else None)
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.check_call(["git", "-C", str(repo), "add", "a.txt"])
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@x.test", "commit", "-q", "-m", "one"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    monitored["on"] = False
    assert len(head.strip()) == 40
    assert made.count(THIS) == 0 and made.answered[THIS, "git"] == 4
    assert [argv[-1] for argv in seen] == [str(repo), "a.txt", "one", "HEAD"], "a test that counts starts still sees them"


def test_an_answer_is_a_finished_popen(ledger, tmp_path) -> None:
    ledger()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    argv = ["git", "rev-parse", "--is-inside-work-tree"]
    with subprocess.Popen(argv, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        assert proc.poll() == 0 and proc.wait(timeout=1) == 0 and proc.args == argv
        assert proc.communicate() == (b"true\n", b"")
    with subprocess.Popen(argv, cwd=tmp_path, stdout=subprocess.PIPE, text=True) as proc:
        assert isinstance(proc.stdout, io.TextIOWrapper) and list(proc.stdout) == ["true\n"]
        proc.kill()
    with open(tmp_path / "out", "w+b") as out:
        subprocess.run(argv, cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT, check=True)
        out.seek(0)
        assert out.read() == b"true\n"
    with pytest.raises(subprocess.CalledProcessError) as failed:
        subprocess.run(["git", "config", "--get", "no.such"], cwd=tmp_path, check=True, capture_output=True)
    assert (failed.value.returncode, failed.value.stdout, failed.value.stderr) == (1, b"", b"")


def test_a_row_can_keep_every_command_real(ledger, tmp_path) -> None:
    ledger(f"{THIS}\t0\tnothing\tmeasures git")
    with pytest.raises(process_starts.ProcessStartRefused):
        subprocess.run(["git", "init", "-q", str(tmp_path / "r")])


def test_git_from_another_place_on_path_is_not_answered(ledger, tmp_path) -> None:
    ledger()
    stub = tmp_path / "bin" / ("git.exe" if os.name == "nt" else "git")
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\n", encoding="utf-8")
    stub.chmod(0o755)
    with pytest.raises(process_starts.ProcessStartRefused):
        subprocess.run(["git", "init", str(tmp_path / "r")], env={**os.environ, "PATH": str(stub.parent)})


# --- our own programs in process -------------------------------------------


def test_a_proven_file_runs_its_python_programs_in_process(ledger, tmp_path) -> None:
    made = ledger(f"{THIS}\t0\tgit+scripts")
    script = tmp_path / "tool.py"
    script.write_text(
        "import os, sys\nprint(sys.argv[1], sys.stdin.read(), os.environ['X'], os.getcwd())\n"
        "print('bad', file=sys.stderr)\nsys.exit(3)\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, str(script), "arg"], input="given", capture_output=True, text=True, cwd=tmp_path,
        env={**os.environ, "X": "x"},
    )
    assert (done.returncode, done.stdout, done.stderr) == (3, f"arg given x {tmp_path}\n", "bad\n")
    assert made.count(THIS) == 0 and made.answered[THIS, "script"] == 1 and "X" not in os.environ


@pytest.mark.skipif(os.name == "nt", reason="POSIX runs a file by its first line")
@pytest.mark.parametrize("first, answered", [("/usr/bin/env python3", True), (sys.executable, True), ("/bin/sh", False)])
def test_a_file_that_names_python_on_its_first_line_is_a_python_program(ledger, tmp_path, first, answered) -> None:
    made = ledger(f"{THIS}\t1\tgit+scripts")
    tool = tmp_path / "tool"
    tool.write_text(f"#!{first}\n" + ("import sys; print(sys.argv)\n" if answered else "echo hi\n"), encoding="utf-8")
    tool.chmod(0o755)
    out = subprocess.run([str(tool), "x"], capture_output=True, text=True).stdout
    assert out == (f"{[str(tool), 'x']}\n" if answered else "hi\n")
    assert made.count(THIS) == (0 if answered else 1)


def test_programs_of_other_files_are_started(ledger) -> None:
    ledger()
    with pytest.raises(process_starts.ProcessStartRefused):
        subprocess.run([sys.executable, "-c", "pass"])


def test_a_program_nobody_waits_for_is_started(ledger) -> None:
    ledger(f"{THIS}\t0\tgit+scripts")
    with pytest.raises(process_starts.ProcessStartRefused):
        subprocess.Popen([sys.executable, "-c", "pass"])


# --- counting and proving --------------------------------------------------


def _report(outcomes: dict, started: list, answered: list = (), **more) -> dict:
    return {
        "started": [list(s) for s in started], "answered": [list(a) for a in answered], "outside": 0,
        "collected": {t.split("::")[0]: 1 for t in outcomes}, "partly": [], "fast_only": [], "outcomes": outcomes, "lost": [], **more,
    }


def test_measured_rows_prove_files_and_lower_numbers() -> None:
    passed = {"a.py::t": "passed", "b.py::t": "passed", "c.py::t": "passed", "d.py::t": "passed"}
    started = _report(passed, [("a.py", False, "python", 5), ("b.py", False, "python", 4), ("d.py", False, "ssh", 1)], fast_only=["d.py"])
    answered = _report(
        {**passed, "b.py::t": "failed"}, [("a.py", False, "node", 1), ("d.py", False, "ssh", 1)],
        [("a.py", "script", 5), ("b.py", "script", 4)], fast_only=["d.py"],
    )
    before = {"b.py": Row(9, GIT, "starts the launcher itself"), "c.py": Row(3), "z.py": Row(7)}
    rows, differ = process_starts.measured_rows(before, started, answered)
    assert rows == {
        "a.py": Row(1, SCRIPTS, "node 1"), "b.py": Row(4, GIT, "starts the launcher itself"),
        "d.py": Row(1, GIT, "ssh 1", True), "z.py": Row(7),
    }
    assert differ == ["b.py"]


def test_a_file_whose_worker_died_is_not_counted_and_not_proven() -> None:
    passed = {"a.py::t": "passed", "b.py::t": "passed"}
    started = _report(passed, [("a.py", False, "python", 2)], lost=["b.py"])
    answered = _report(passed, [], [("a.py", "script", 2)], lost=["a.py"])
    before = {"b.py": Row(5)}
    assert process_starts.measured_rows(before, started, answered)[0] == {"a.py": Row(2, GIT, "python 2"), "b.py": Row(5)}


def test_a_skipped_or_unselected_test_lowers_no_number() -> None:
    report = _report({"a.py::t": "passed", "a.py::u": "skipped", "b.py::t": "passed"}, [], partly=["b.py"])
    before = {"a.py": Row(2), "b.py": Row(3)}
    assert process_starts.measured_rows(before, report, report)[0] == before


# --- a whole session -------------------------------------------------------


def test_a_session_fails_for_a_start_too_many_and_for_a_process_left_behind(tmp_path) -> None:
    (tmp_path / process_starts.LIST_PATH).parent.mkdir(parents=True)
    (tmp_path / process_starts.LIST_PATH).write_text("test_left.py\t1\tgit\tpython 1\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_new.py").write_text(
        "import subprocess, sys\ndef test_new():\n    subprocess.run([sys.executable, '-V'])\n", encoding="utf-8"
    )
    (tmp_path / "test_left.py").write_text(
        textwrap.dedent(
            """
            import subprocess, sys
            def test_left():
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            """
        ),
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COORDINATOR_TEST_", "PYTEST_"))}
    env["PYTHONPATH"] = str(Path(process_starts.__file__).resolve().parents[2])

    def session(*arguments: str) -> subprocess.CompletedProcess:
        command = [sys.executable, "-m", "pytest", "-q", "-p", "coordinator_core.testing.process_starts", *arguments]
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)

    new = session("test_new.py")
    assert new.returncode == 1 and "test_new.py::test_new started a process" in new.stdout
    left = session("test_left.py")
    assert left.returncode == 1 and "1 passed" in left.stdout
    assert "test_left.py::test_left (call) left a process running" in left.stderr


def test_a_sample_of_the_proven_files_passes_both_ways() -> None:
    """Three of them, others each day."""
    import datetime

    root = Path(process_starts.__file__).resolve().parents[2]
    proven = sorted(f for f, row in process_starts.StartList(root / process_starts.LIST_PATH).rows.items() if row.answers == SCRIPTS)
    if not proven:
        pytest.skip("no file is listed as proven")
    day = datetime.date.today().toordinal()
    sample = {proven[(day * 3 + n) % len(proven)] for n in range(3)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.testing.process_starts", "check", *sorted(sample), "-q", "-p", "no:cacheprovider"],
        cwd=root, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout[-4000:]
