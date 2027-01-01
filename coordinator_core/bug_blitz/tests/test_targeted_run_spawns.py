"""targeted_run in a shared git tree: the Verdicts table, dirt in reach, and no clone or HEAD-tree git argv."""
from __future__ import annotations

import json
import subprocess
import sys

import jsonschema
import pytest

from coordinator_core.bug_blitz import foreign_edits, targeted_run
from coordinator_core.testing import git_setup
from coordinator_core.bug_blitz.contract import EXIT_CODES, record_schema_path
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    (root / "tests" / "test_good.py").write_text("def test_ok():\n    assert True\n")
    (root / "tests" / "test_bad.py").write_text("def test_nope():\n    assert False\n")
    (root / "tests" / "test_widget.py").write_text("def test_w():\n    assert True\n")
    (root / "pkg" / "widget.py").write_text("X = 1\n")
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{sys.executable}"\n---\n', encoding="utf-8")
    return root


def _row(repo, surface, row_id: str = "row-1"):
    path = repo / f"{row_id}.yaml"
    path.write_text(f"id: {row_id}\nsurface: {surface}\n")
    return path


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_select_js_covering_tests_from_git_index(tmp_path: Path) -> None:
    root = tmp_path / "js"
    (root / "src").mkdir(parents=True)
    (root / "src" / "foo.ts").write_text("")
    (root / "src" / "foo.test.ts").write_text("")
    (root / "src" / "bar.spec.tsx").write_text("")
    git_setup.run(["git", "init", "-q"], cwd=root, check=True, **no_console_creationflags())
    git_setup.run(["git", "add", "-A"], cwd=root, check=True, **no_console_creationflags())
    row = _row(root, "src/bar.spec.tsx")
    selected, _ = targeted_run.select(root, row, ["src/foo.ts"])
    assert selected == ["src/bar.spec.tsx", "src/foo.test.ts"]


def _ext_row(root):
    """A row yaml outside the repo so it is not itself foreign dirt."""
    path = root.parent / "row-ext.yaml"
    path.write_text("id: row-ext\nsurface: tests/test_dep.py\n")
    return path


def _git(root, *args) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, **no_console_creationflags(),
    )


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """Committed HEAD where tests/test_dep.py fails (VALUE = 0); a dirty pkg/dep.py would make it pass."""
    root = tmp_path / "grepo"
    (root / "tests").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    (root / "pkg" / "dep.py").write_text("VALUE = 0\n")
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{sys.executable}"\n---\n', encoding="utf-8")
    (root / "tests" / "test_dep.py").write_text(
        "from pkg.dep import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n"
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _hold(monkeypatch: pytest.MonkeyPatch, held: dict) -> None:
    from coordinator_core.session import scope

    monkeypatch.setattr(scope, "contested_by_live_peers", lambda paths, sid, cwd=None: held)


def _green_head(root: Path) -> None:
    (root / "tests" / "test_dep.py").write_text("def test_value():\n    assert True\n")
    _git(root, "commit", "-q", "-am", "fix")


@pytest.mark.spawns_process
def test_default_pass_with_no_dirt_is_passed(git_repo) -> None:
    _green_head(git_repo)
    rec = targeted_run.run(git_repo, _ext_row(git_repo))
    assert rec.outcome == "passed"
    assert rec.foreign_holders == ()


@pytest.mark.spawns_process
def test_default_pass_over_peer_dirt_in_reach_is_passed_with_holders(git_repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _hold(monkeypatch, {"pkg/dep.py": ["peer-sess-1"]})
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 1\n")
    record = tmp_path / "rec.json"
    code = targeted_run.main(["--repo", str(git_repo), "--row", str(_ext_row(git_repo)), "--record", str(record)])
    assert code == EXIT_CODES["passed"] == 0
    rec = json.loads(record.read_text())
    assert rec["outcome"] == "passed"
    assert rec["foreign_holders"] == {"pkg/dep.py": ["peer-sess-1"]}
    jsonschema.validate(rec, json.loads(record_schema_path().read_text()))


@pytest.mark.spawns_process
def test_default_fail_over_dirt_in_reach_is_failed_with_holders(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch, {"pkg/dep.py": ["peer-sess-1"]})
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 2\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo))
    assert rec.outcome == "failed"
    assert rec.foreign_holders == (("pkg/dep.py", ("peer-sess-1",)),)
    assert any("test_value" in i for i in rec.failing_ids)


@pytest.mark.spawns_process
def test_fail_with_no_dirt_in_reach_is_failed_without_holders(git_repo) -> None:
    (git_repo / "notes.txt").write_text("unrelated foreign dirt\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo))
    assert rec.outcome == "failed"
    assert rec.foreign_holders == ()
    assert any("test_value" in i for i in rec.failing_ids)


@pytest.mark.spawns_process
def test_own_edit_is_judged_not_treated_as_foreign(git_repo) -> None:
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 1\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo), ["pkg/dep.py"])
    assert rec.outcome == "passed"
    assert rec.foreign_holders == ()


@pytest.mark.spawns_process
def test_default_pass_with_dirt_outside_reach_is_passed_without_holders(git_repo) -> None:
    _green_head(git_repo)
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 5\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo))
    assert rec.outcome == "passed"
    assert rec.foreign_holders == ()


@pytest.mark.spawns_process
def test_committed_head_pass_with_no_dirt_is_passed(git_repo) -> None:
    _green_head(git_repo)
    rec = targeted_run.run(git_repo, _ext_row(git_repo), committed_head=True)
    assert rec.outcome == "passed"
    assert rec.foreign_holders == ()


@pytest.mark.spawns_process
def test_committed_head_pass_over_the_rows_own_dirt_stays_open(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch, {})
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 1\n")
    row = _ext_row(git_repo)
    assert targeted_run.run(git_repo, row, ["pkg/dep.py"]).outcome == "passed"
    rec = targeted_run.run(git_repo, row, ["pkg/dep.py"], committed_head=True)
    assert rec.outcome == "passed-on-foreign-uncommitted"
    assert rec.foreign_holders == (("pkg/dep.py", ("unattributed",)),)
    assert rec.exit_code == 0


@pytest.mark.spawns_process
def test_committed_head_cli_exit_code_is_foreign_uncommitted(git_repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _hold(monkeypatch, {"pkg/dep.py": ["peer-sess-1"]})
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 1\n")
    record = tmp_path / "rec.json"
    code = targeted_run.main(
        ["--repo", str(git_repo), "--row", str(_ext_row(git_repo)), "--record", str(record), "--committed-head"]
    )
    assert code == EXIT_CODES["passed-on-foreign-uncommitted"] == 6
    rec = json.loads(record.read_text())
    assert rec["outcome"] == "passed-on-foreign-uncommitted"
    assert rec["foreign_holders"] == {"pkg/dep.py": ["peer-sess-1"]}
    jsonschema.validate(rec, json.loads(record_schema_path().read_text()))


@pytest.mark.spawns_process
def test_committed_head_fail_over_dirt_is_failed_with_holders(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch, {"pkg/dep.py": ["peer-sess-1"]})
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 2\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo), ["pkg/dep.py"], committed_head=True)
    assert rec.outcome == "failed"
    assert rec.foreign_holders == (("pkg/dep.py", ("peer-sess-1",)),)


@pytest.mark.spawns_process
def test_committed_head_untracked_peer_module_the_test_imports_is_not_passed(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch, {})
    (git_repo / "tests" / "test_dep.py").write_text(
        "from pkg.dep import VALUE\nfrom pkg import extra\n\n\ndef test_value():\n    assert extra.Y == 1\n"
    )
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "test imports extra")
    (git_repo / "pkg" / "extra.py").write_text("Y = 1\n")
    rec = targeted_run.run(git_repo, _ext_row(git_repo), committed_head=True)
    assert rec.outcome == "passed-on-foreign-uncommitted"
    assert [p for p, _ in rec.foreign_holders] == ["pkg/extra.py"]
    assert targeted_run.run(git_repo, _ext_row(git_repo)).outcome == "passed"


@pytest.mark.spawns_process
def test_committed_head_with_an_unreadable_status_is_no_runner_and_default_keeps_judging(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _green_head(git_repo)
    real = foreign_edits.run_git

    class _Failed:
        returncode = 128
        stdout = ""
        stderr = "fatal: boom"

    monkeypatch.setattr(foreign_edits, "run_git", lambda argv, **k: _Failed() if argv[0] == "status" else real(argv, **k))
    rec = targeted_run.run(git_repo, _ext_row(git_repo), committed_head=True)
    assert rec.outcome == "no-runner"
    assert rec.exit_code is None
    jsonschema.validate(rec.to_json(), json.loads(record_schema_path().read_text()))
    assert targeted_run.run(git_repo, _ext_row(git_repo)).outcome == "passed"


@pytest.mark.spawns_process
def test_dirt_appearing_during_the_run_is_in_the_union(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _green_head(git_repo)
    _hold(monkeypatch, {"pkg/dep.py": ["peer-sess-1"]})
    real = targeted_run._run_plans
    (git_repo / "tests" / "test_dep.py").write_text(
        "from pkg.dep import VALUE\n\n\ndef test_value():\n    assert True\n"
    )
    _git(git_repo, "commit", "-q", "-am", "imports dep")

    def run_then_peer_edits(plans, cwd, timeout):
        out = real(plans, cwd, timeout)
        (git_repo / "pkg" / "dep.py").write_text("VALUE = 9\n")
        return out

    monkeypatch.setattr(targeted_run, "_run_plans", run_then_peer_edits)
    rec = targeted_run.run(git_repo, _ext_row(git_repo))
    assert rec.outcome == "passed"
    assert rec.foreign_holders == (("pkg/dep.py", ("peer-sess-1",)),)


@pytest.mark.spawns_process
def test_no_git_argv_clones_or_builds_a_head_tree(git_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch, {})
    seen: list[list[str]] = []
    for mod in (targeted_run, foreign_edits):
        real = mod.run_git
        monkeypatch.setattr(mod, "run_git", lambda argv, _real=real, **k: seen.append(list(argv)) or _real(argv, **k))
    (git_repo / "pkg" / "dep.py").write_text("VALUE = 1\n")
    row = _ext_row(git_repo)
    targeted_run.run(git_repo, row)
    targeted_run.run(git_repo, row, ["pkg/dep.py"], committed_head=True)
    assert seen
    flat = {tok for argv in seen for tok in argv}
    assert not flat & {"clone", "read-tree", "checkout-index", "worktree"}


@pytest.mark.spawns_process
def test_js_dirt_in_reach_is_the_nearest_package_json_directory(tmp_path: Path) -> None:
    root = tmp_path / "jsrepo"
    (root / "web" / "src").mkdir(parents=True)
    (root / "other").mkdir()
    (root / "web" / "package.json").write_text("{}")
    (root / "web" / "a.test.ts").write_text("")
    (root / "other" / "b.test.ts").write_text("")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "web" / "src" / "x.ts").write_text("export {}\n")
    (root / "other" / "y.ts").write_text("export {}\n")
    assert targeted_run._dirt_in_reach(root, ["web/a.test.ts"], [], False) == ["web/src/x.ts"]
    assert targeted_run._dirt_in_reach(root, ["web/a.test.ts"], ["web/src/x.ts"], False) == []
    assert targeted_run._dirt_in_reach(root, ["web/a.test.ts"], ["web/src/x.ts"], True) == ["web/src/x.ts"]
