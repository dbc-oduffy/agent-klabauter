"""reap_green: batched member-test run, in-place close of all-green tf rows, HEAD-stamped record."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.bug_blitz import reap_green, targeted_run
from coordinator_core.bug_blitz.contract import REAP_CLOSED_BY, ReapRecord, reap_record_rel
from coordinator_core.git import git_state

pytestmark = pytest.mark.complete

SHA = "a" * 40


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


@pytest.fixture
def spawns(monkeypatch):
    calls: list[list[str]] = []
    real = targeted_run._spawn_pytest_capped

    def counting(resolved, cwd, timeout):
        calls.append(list(resolved))
        return real(resolved, cwd, timeout)

    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", counting)
    return calls


def _row(repo: Path, slug: str, body: str, *, tags=("tf",), status="open") -> str:
    path = repo / "state" / "bug-backlog" / f"2026-11-12-{slug}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    tag_lines = "".join(f"  - {t}\n" for t in tags)
    indented = "\n".join("  " + line for line in body.splitlines())
    path.write_text(
        f"created: 2026-11-12\ntitle: \"TF: {slug}\"\nbody: |-\n{indented}\nstatus: {status}\n"
        f"surface: tests/{slug}.py\nseverity: P1\nfrom_repo: x\ntags:\n{tag_lines}"
        "evidence: scratch/old.txt\n",
        encoding="utf-8",
    )
    return path.stem


def _fm(repo: Path, row_id: str) -> dict:
    return yaml.safe_load((repo / "state" / "bug-backlog" / f"{row_id}.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / ".git" / "refs" / "heads" / "main").write_text(SHA + "\n")
    (root / "tests").mkdir()
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    (root / "tests" / "test_good.py").write_text("def test_ok():\n    assert True\n")
    (root / "tests" / "test_bad.py").write_text(
        "def test_nope():\n    assert False\n\ndef test_fine():\n    assert True\n"
    )
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{sys.executable}"\n---\n', encoding="utf-8")
    return root


def test_member_nodeids_parses_mint_body_shapes():
    body = (
        "Failing tests and first message line:\n"
        "- tests/test_a.py::test_x :: assert 1 == 2\n"
        "- tests/test_a.py::TestC::test_y\n"
        "- tests/test_b.py :: boom\n"
    )
    assert reap_green.member_nodeids(body) == [
        ("tests/test_a.py", "tests/test_a.py::test_x"),
        ("tests/test_a.py", "tests/test_a.py::TestC::test_y"),
        ("tests/test_b.py", "tests/test_b.py"),
    ]


def test_reap_closes_green_row_and_keeps_red_row_at_default_args(repo, spawns):
    green = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    red = _row(repo, "bad", "Failing tests:\n- tests/test_bad.py::test_nope")

    record = reap_green.reap(repo)

    assert record.head_sha == git_state.head_sha(repo) == SHA
    assert record.green == (green,)
    assert record.red == (red,)
    closed = _fm(repo, green)
    assert closed["status"] == "closed"
    assert closed["closed_by"] == REAP_CLOSED_BY
    assert closed["evidence"] == reap_record_rel()
    assert str(closed["closed_at"])
    assert _fm(repo, red)["status"] == "open"
    on_disk = ReapRecord.from_json(json.loads((repo / reap_record_rel()).read_text()))
    assert on_disk == record


def test_reap_spawns_once_per_chunk_not_per_row(repo, spawns):
    for i in range(4):
        (repo / "tests" / f"test_g{i}.py").write_text("def test_ok():\n    assert True\n")
        _row(repo, f"g{i}", f"Failing tests:\n- tests/test_g{i}.py::test_ok")
    _row(repo, "bad", "Failing tests:\n- tests/test_bad.py::test_nope")

    record = reap_green.reap(repo, chunk_files=3)

    assert len(record.green) == 4 and len(record.red) == 1
    assert len(spawns) == 2  # five files in chunks of three


def test_file_only_member_is_red_when_any_test_in_file_fails(repo, spawns):
    row = _row(repo, "wholefile", "Failing tests:\n- tests/test_bad.py")
    record = reap_green.reap(repo)
    assert record.red == (row,)


def test_member_green_when_only_a_sibling_test_in_its_file_fails(repo, spawns):
    row = _row(repo, "sibling", "Failing tests:\n- tests/test_bad.py::test_fine")
    record = reap_green.reap(repo)
    assert record.green == (row,)


def test_member_node_that_no_longer_exists_is_unrun_not_green(repo, spawns):
    gone = _row(repo, "renamed", "Failing tests:\n- tests/test_good.py::test_renamed_away")
    ok = _row(repo, "ok", "Failing tests:\n- tests/test_good.py::test_ok")
    record = reap_green.reap(repo)
    assert record.unrun == {gone: "member not collected"}
    assert record.green == (ok,)
    assert _fm(repo, gone)["status"] == "open"


def test_collection_error_row_stays_open_and_unrun(repo, spawns):
    (repo / "tests" / "test_broken.py").write_text("import no_such_module_xyz\n")
    row = _row(repo, "broken", "Failing tests:\n- tests/test_broken.py::test_a")
    good = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")

    record = reap_green.reap(repo)

    assert record.unrun == {row: "collection error"}
    assert record.green == (good,)
    assert _fm(repo, row)["status"] == "open"


def test_refused_chunk_is_split_then_unrun_never_closed(repo, spawns, monkeypatch):
    monkeypatch.setattr(targeted_run, "admit", lambda argv, root: False)
    row = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    record = reap_green.reap(repo)
    assert not spawns
    assert record.green == () and record.unrun == {row: "chunk refused by the Tier-T classifier"}
    assert _fm(repo, row)["status"] == "open"


def test_timeout_halves_chunk_then_marks_unrun(repo, monkeypatch):
    calls = []

    def timed_out(resolved, cwd, timeout):
        calls.append(resolved)
        return targeted_run._TIMEOUT_EXIT, ""

    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", timed_out)
    a = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    b = _row(repo, "bad", "Failing tests:\n- tests/test_bad.py::test_nope")
    record = reap_green.reap(repo, timeout=7)
    assert len(calls) == 3  # the pair, then each file alone
    assert set(record.unrun) == {a, b} and "timed out after 7s" in record.unrun[a]


def test_rows_without_runnable_members_are_unrun(repo, spawns):
    no_members = _row(repo, "prose", "A prose report with no test list")
    js = _row(repo, "js", "Failing tests:\n- web/widget.test.ts::renders")
    gone = _row(repo, "gone", "Failing tests:\n- tests/test_missing.py::test_a")
    non_tf = _row(repo, "other", "Failing tests:\n- tests/test_good.py::test_ok", tags=("misc",))

    record = reap_green.reap(repo)

    assert set(record.unrun) == {no_members, js, gone}
    assert non_tf not in record.unrun and not record.green and not spawns
    assert _fm(repo, non_tf)["status"] == "open"


def test_closed_rows_are_not_reaped_again(repo, spawns):
    _row(repo, "done", "Failing tests:\n- tests/test_good.py::test_ok", status="closed")
    record = reap_green.reap(repo)
    assert record.green == record.red == () and not spawns


def _two_good_rows(repo):
    (repo / "tests" / "test_g2.py").write_text("def test_ok():\n    assert True\n")
    a = _row(repo, "a", "Failing tests:\n- tests/test_good.py::test_ok")
    b = _row(repo, "b", "Failing tests:\n- tests/test_g2.py::test_ok")
    return a, b  # sorted files: test_g2.py (b) runs in chunk 1, test_good.py (a) in chunk 2


def _on_disk(repo) -> ReapRecord:
    return ReapRecord.from_json(json.loads((repo / reap_record_rel()).read_text()))


def test_kill_after_first_chunk_keeps_the_finished_row(repo, monkeypatch):
    a, b = _two_good_rows(repo)
    real = reap_green._run_chunk
    calls = []

    def kill_on_second(files, root, timeout, verdicts, deadline=None):
        calls.append(files)
        if len(calls) == 2:
            raise KeyboardInterrupt
        real(files, root, timeout, verdicts, deadline)

    monkeypatch.setattr(reap_green, "_run_chunk", kill_on_second)
    with pytest.raises(KeyboardInterrupt):
        reap_green.reap(repo, chunk_files=1)

    record = _on_disk(repo)
    assert record.green == (b,) and record.head_sha == SHA
    assert _fm(repo, b)["status"] == "closed" and _fm(repo, a)["status"] == "open"
    assert not (repo / (reap_record_rel() + ".tmp")).exists()


def test_rerun_at_same_head_skips_verdicted_rows_and_other_head_reruns(repo, spawns):
    green, red = (
        _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok"),
        _row(repo, "bad", "Failing tests:\n- tests/test_bad.py::test_nope"),
    )
    reap_green.reap(repo)
    assert len(spawns) == 1

    again = reap_green.reap(repo)
    assert len(spawns) == 1  # nothing re-run
    assert again.green == (green,) and again.red == (red,)

    (repo / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    other = reap_green.reap(repo)
    assert len(spawns) == 2  # the still-open red row re-runs at a new head
    assert other.head_sha == "b" * 40 and other.red == (red,) and other.green == ()


def test_resume_after_kill_runs_only_the_unfinished_chunk(repo, monkeypatch):
    a, b = _two_good_rows(repo)
    real = reap_green._run_chunk
    ran: list[list[str]] = []

    def killing(files, root, timeout, verdicts, deadline=None):
        if ran:
            raise KeyboardInterrupt
        ran.append(files)
        real(files, root, timeout, verdicts, deadline)

    monkeypatch.setattr(reap_green, "_run_chunk", killing)
    with pytest.raises(KeyboardInterrupt):
        reap_green.reap(repo, chunk_files=1)

    resumed: list[list[str]] = []

    def recording(files, root, timeout, verdicts, deadline=None):
        resumed.append(files)
        real(files, root, timeout, verdicts, deadline)

    monkeypatch.setattr(reap_green, "_run_chunk", recording)
    record = reap_green.reap(repo, chunk_files=1)
    assert resumed == [["tests/test_good.py"]]
    assert record.green == (a, b)


def test_budget_exhausted_stops_between_chunks_and_records_budget_unrun(repo, spawns):
    a, b = _two_good_rows(repo)
    record = reap_green.reap(repo, chunk_files=1, budget=0)
    assert len(spawns) == 1  # the first chunk always runs
    assert record.green == (b,) and record.unrun == {a: "budget"}
    assert _on_disk(repo) == record and _fm(repo, a)["status"] == "open"

    resumed = reap_green.reap(repo, chunk_files=1, budget=None)
    assert resumed.green == (a, b) and not resumed.unrun


def test_default_budget_is_finite_and_bounded():
    assert 0 < reap_green.DEFAULT_BUDGET_S < 900


def test_main_passes_budget_to_reap(monkeypatch, capsys):
    seen = {}

    def fake(root, *, budget):
        seen.update(root=root, budget=budget)
        return ReapRecord(head_sha=SHA, ran_at="t")

    monkeypatch.setattr(reap_green, "reap", fake)
    assert reap_green.main(["R", "--budget", "12"]) == 0
    assert seen == {"root": Path("R"), "budget": 12.0}
    assert reap_green.main(["R"]) == 0 and seen["budget"] == reap_green.DEFAULT_BUDGET_S


def _load_cli():
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "bug-backlog-reap.py"
    spec = importlib.util.spec_from_file_location("bug_backlog_reap_cli", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_help_exits_zero_and_missing_repo_is_usage_error(capsys):
    cli = _load_cli()
    assert cli.main(["--help"]) == 0
    assert "bug-backlog-reap" in capsys.readouterr().out
    assert cli.main([]) == 2
    assert cli.main(["--bogus", "x"]) == 2
    assert cli.main(["--repo", "R", "--budget", "soon"]) == 2


def test_cli_passes_budget_through(monkeypatch):
    cli = _load_cli()
    seen = []
    monkeypatch.setattr(cli, "_import_reap", lambda: lambda a: seen.append(a) or 0)
    assert cli.main(["--repo", "R", "--budget=30"]) == 0 and seen == [["R", "--budget", "30"]]


@pytest.mark.parametrize("argv", [["--repo", "R"], ["--repo=R"]])
def test_cli_delegates_repo_to_reap_main(monkeypatch, argv):
    cli = _load_cli()
    seen = []
    monkeypatch.setattr(cli, "_import_reap", lambda: lambda a: seen.append(a) or 0)
    assert cli.main(argv) == 0 and seen == [["R"]]


def test_cli_failure_is_exit_one_and_engine_unavailable_is_exit_one(monkeypatch):
    cli = _load_cli()
    # A real start puts the script's own folder on sys.path.
    monkeypatch.syspath_prepend(str(Path(cli.__file__).parent))

    def boom(_args):
        raise ValueError("no record")

    monkeypatch.setattr(cli, "_import_reap", lambda: boom)
    assert cli.main(["--repo", "R"]) == 1

    def unavailable():
        raise RuntimeError("engine off path")

    monkeypatch.setattr(cli, "_import_reap", unavailable)
    assert cli.main(["--repo", "R"]) == 1


def test_a_spent_deadline_inside_a_chunk_records_budget_and_spawns_nothing(tmp_path, monkeypatch):
    """The budget binds inside a chunk's halving retries, not only between chunks."""
    import time as _time

    from coordinator_core.bug_blitz import reap_green, targeted_run

    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", lambda *a, **k: pytest.fail("no spawn past the deadline"))
    verdicts: dict = {}
    reap_green._run_chunk(["t/test_a.py", "t/test_b.py"], tmp_path, 300, verdicts, _time.monotonic() - 1)
    assert verdicts == {"t/test_a.py": {"unrun": "budget"}, "t/test_b.py": {"unrun": "budget"}}


def test_a_chunk_timeout_is_capped_at_the_budget_left(tmp_path, monkeypatch):
    import time as _time

    from coordinator_core.bug_blitz import reap_green, targeted_run

    seen = []
    monkeypatch.setattr(targeted_run, "head_for", lambda root, files: ("x", ["python3", "-m", "pytest"]))
    monkeypatch.setattr(targeted_run, "_pytest_spawn_refusal", lambda argv, root: None)
    monkeypatch.setattr(targeted_run, "admit", lambda argv, root: True)
    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", lambda argv, root, timeout: seen.append(timeout) or (0, ""))
    reap_green._run_chunk(["t/test_a.py"], tmp_path, 300, {}, _time.monotonic() + 30)
    assert seen and seen[0] <= 30


def _pin(repo: Path, tmp_path: Path) -> str:
    fake = tmp_path / "bin" / "python3.13"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    (repo / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{fake}"\n---\n', encoding="utf-8")
    return str(fake)


def test_reap_spawns_pytest_under_the_repo_pin_and_an_engine_root_keeps_the_engine_interpreter(
    repo, tmp_path, monkeypatch
):
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_imports_pytest", lambda command: True)
    argv0 = []
    monkeypatch.setattr(
        targeted_run, "_spawn_pytest_capped", lambda resolved, cwd, timeout: argv0.append(resolved[0]) or (0, "")
    )
    (repo / "coordinator.local.md").unlink()
    (repo / "coordinator_core").mkdir()
    _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    reap_green.reap(repo)
    assert argv0 == [sys.executable]
    (repo / "coordinator_core").rmdir()

    (repo / "state" / "scratch").mkdir(parents=True, exist_ok=True)
    (repo / reap_record_rel()).unlink(missing_ok=True)
    pin = _pin(repo, tmp_path)
    _row(repo, "good2", "Failing tests:\n- tests/test_good.py::test_ok")
    reap_green.reap(repo)
    assert argv0[-1] == pin != sys.executable


def test_foreign_repo_with_no_pin_and_no_path_pytest_is_unrun_naming_the_defect(repo, monkeypatch):
    (repo / "coordinator.local.md").unlink()
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_path_python", lambda name: None)
    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", lambda *a, **k: pytest.fail("no spawn"))
    row = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    record = reap_green.reap(repo)
    assert record.unrun[row].startswith("pinned interpreter unresolved: interpreter-pin-defect")


def test_unresolved_pin_is_unrun_naming_the_pin_never_the_engine_interpreter(repo, monkeypatch):
    (repo / "coordinator.local.md").write_text(
        '---\ntargeted_test_python: "/no/such/python-xyz"\n---\n', encoding="utf-8"
    )
    monkeypatch.setattr(targeted_run, "_spawn_pytest_capped", lambda *a, **k: pytest.fail("no spawn"))
    row = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    record = reap_green.reap(repo)
    assert record.unrun[row].startswith("pinned interpreter unresolved: /no/such/python-xyz")


def test_a_member_whose_parameter_id_holds_spaces_is_green_when_it_passes_and_red_when_it_fails(tmp_path):
    (tmp_path / "test_p.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('c', ['rm -rf ./a', 'ln -f b'])\n"
        "def test_x(c):\n    assert c != 'ln -f b', '[1] - [2]'\n"
    )
    argv = [sys.executable, "-m", "pytest", *reap_green._PYTEST_FLAGS, "test_p.py"]
    out = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    verdicts: dict = {}
    reap_green._record_run(["test_p.py"], 1, out, verdicts)

    def verdict(param):
        return reap_green._row_verdict([("test_p.py", f"test_p.py::test_x[{param}]")], verdicts)[0]

    assert (verdict("rm -rf ./a"), verdict("ln -f b"), verdict("rm -rf")) == ("green", "red", "unrun")


def test_unparsed_failure_records_pytests_own_error_line_bounded_to_one_line():
    verdicts: dict = {}
    out = "collecting ...\nERROR: file or directory not found: tests/x.py\n" + "tail\n" * 3
    reap_green._record_run(["a.py"], 4, out, verdicts)
    assert verdicts["a.py"] == {"unrun": "pytest exit 4: ERROR: file or directory not found: tests/x.py"}
    reap_green._record_run(["a.py"], 2, "/x/python: No module named pytest\n", verdicts)
    assert verdicts["a.py"] == {"unrun": "pytest exit 2: /x/python: No module named pytest"}
    reap_green._record_run(["a.py"], 3, "E" * 500, verdicts)
    assert "\n" not in verdicts["a.py"]["unrun"] and len(verdicts["a.py"]["unrun"]) < 230
    reap_green._record_run(["a.py"], 3, "", verdicts)
    assert verdicts["a.py"] == {"unrun": "pytest exit 3 with no parsed failure"}


def test_main_says_nothing_ran_and_names_the_dominant_reason_when_all_unrun(monkeypatch, capsys):
    unrun = {"a": "pytest exit 1: boom", "b": "pytest exit 1: boom", "c": "budget"}
    record = ReapRecord(head_sha=SHA, ran_at="t", unrun=unrun)
    monkeypatch.setattr(reap_green, "reap", lambda root, *, budget: record)
    reap_green.main(["R"])
    out = capsys.readouterr().out
    assert "nothing ran: all 3 rows unrun" in out and "(2 rows): pytest exit 1: boom" in out


def test_main_prints_no_nothing_ran_line_when_a_row_settled(monkeypatch, capsys):
    record = ReapRecord(head_sha=SHA, ran_at="t", green=("g",), unrun={"a": "budget"})
    monkeypatch.setattr(reap_green, "reap", lambda root, *, budget: record)
    reap_green.main(["R"])
    assert "nothing ran" not in capsys.readouterr().out


def test_a_new_head_reaches_unrun_rows_before_the_last_pass_reds(repo, spawns):
    bad = _row(repo, "bad", "Failing tests:\n- tests/test_bad.py::test_nope")
    good = _row(repo, "good", "Failing tests:\n- tests/test_good.py::test_ok")
    first = reap_green.reap(repo, chunk_files=1, budget=0)
    assert first.red == (bad,) and first.unrun == {good: "budget"}

    (repo / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    second = reap_green.reap(repo, chunk_files=1, budget=0)
    assert second.green == (good,) and second.unrun == {bad: "budget"}
