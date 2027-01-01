"""A later fire of one run skips the test files that passed whole in an earlier fire on an identical tree."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.testing import leg_batch, leg_credit
from coordinator_core.testing.leg_reporter import engine_root
from coordinator_core.win_portability import no_console_creationflags

SLEEP_S = 6
#: Holds two sleeping files plus their start-up, never three.
BUDGET_S = 18


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True, **no_console_creationflags())


class _Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "repo"
        self.log = tmp_path / "ran.log"
        self.root.mkdir()
        self.write("pytest.ini", "[pytest]\n")
        self.write("coordinator.local.md",
                   f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_file(self, name: str, *bodies: str) -> str:
        """A test file whose n-th test logs `<name>` and then runs `bodies[n]`; its repo-relative path."""
        lines = ["import time", "import pytest", ""]
        for n, body in enumerate(bodies):
            lines += [f"def test_{n}():",
                      f"    with open({str(self.log)!r}, 'a') as fh:",
                      f"        fh.write('{name}\\n')",
                      f"    {body}", ""]
        rel = f"tests/test_{name}.py"
        self.write(rel, "\n".join(lines))
        return rel

    def commit(self) -> None:
        _git(self.root, "init", "-q")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "seed")

    def fire(self, targets: list[str], *, run_id: str | None = "run-1", budget_s: float = BUDGET_S) -> tuple[dict, list[str]]:
        """One `test_leg_run.main` invocation: its result and the names of the tests it started."""
        self.log.write_text("", encoding="utf-8")
        out = self.tmp / "out" / "test.json"
        ids = ["--run-id", run_id] if run_id else []
        tlr.main(["--repo-root", str(self.root), *ids, "--budget-s", str(budget_s), "--out", str(out), "--", *targets])
        return json.loads(out.read_text(encoding="utf-8")), self.log.read_text(encoding="utf-8").split()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(leg_batch, "worker_cap", lambda n_legs: 1)
    # The engine here is this shared checkout, which other sessions edit while the test runs: hold one reading of it.
    engine, tree = Path(engine_root()), leg_credit._tree
    held = tree(engine, [""], time.monotonic() + 60)
    monkeypatch.setattr(leg_credit, "_tree",
                        lambda root, folders, deadline: held if root == engine else tree(root, folders, deadline))
    return _Repo(tmp_path)


def _credited(result: dict) -> list[str]:
    return sorted(e["file"] for e in result.get("credited_files", []))


def test_a_set_too_long_for_one_fire_passes_over_two_fires(repo):
    targets = [repo.test_file(name, f"time.sleep({SLEEP_S})") for name in ("a", "b", "c")]
    repo.commit()

    first, _ = repo.fire(targets)
    assert first["over_budget"] is True
    assert first["tests_run"] >= 1
    assert "credited_files" not in first and "tests_credited" not in first

    second, ran = repo.fire(targets)
    assert (second["status"], second["over_budget"]) == ("pass", False)
    credited = _credited(second)
    assert credited
    assert {e["fire"] for e in second["credited_files"]} == {"run-1#1"}
    assert second["tests_credited"] == len(credited)
    assert second["tests_run"] == len(ran) == len(targets) - len(credited)
    assert not {f"tests/test_{name}.py" for name in ran} & set(credited)


def _four_files(repo) -> list[str]:
    """A finished verdict is replayed for the same target set, so a fire that must run a leg names a new one."""
    return [repo.test_file(name, "pass") for name in ("a", "b", "c", "d")]


def test_a_changed_source_file_reruns_an_unchanged_test_file(repo):
    repo.write("src.py", "VALUE = 1\n")
    targets = _four_files(repo)
    repo.commit()
    repo.fire(targets[:2])
    unchanged, ran = repo.fire(targets[:3])
    assert _credited(unchanged) == targets[:2]
    assert ran == ["c"]

    repo.write("src.py", "VALUE = 2\n")
    changed, ran = repo.fire(targets)
    assert "credited_files" not in changed
    assert sorted(ran) == ["a", "b", "c", "d"]


def test_only_a_wholly_passed_file_is_credited_and_a_timed_out_fire_still_names_it(repo):
    good = repo.test_file("good", "pass")
    failed = repo.test_file("failed", "assert False")
    skipped = repo.test_file("skipped", "pass", "pytest.skip('no')")
    partial = repo.test_file("partial", "pass", "time.sleep(120)")
    targets = [good, failed, skipped, partial]
    repo.commit()

    repo.fire(targets, budget_s=12)
    second, ran = repo.fire(targets, budget_s=12)
    assert second["over_budget"] is True
    assert _credited(second) == [good]
    assert second["tests_credited"] == 1
    assert "good" not in ran
    assert {"failed", "skipped", "partial"} <= set(ran)


def test_another_run_id_gets_no_credit(repo):
    targets = [repo.test_file("a", "pass"), repo.test_file("b", "pass")]
    repo.commit()
    repo.fire(targets)
    other, ran = repo.fire(targets, run_id="run-2")
    assert "credited_files" not in other
    assert sorted(ran) == ["a", "b"]


def test_a_failing_git_gives_no_credit_and_the_leg_still_runs(repo, monkeypatch):
    targets = _four_files(repo)
    repo.commit()
    repo.fire(targets[:2])

    def fail(*_args, **_kwargs):
        raise OSError("git failed")

    monkeypatch.setattr(leg_credit, "_git", fail)
    result, ran = repo.fire(targets[:3])
    assert result["status"] == "pass"
    assert "credited_files" not in result
    assert sorted(ran) == ["a", "b", "c"]


def test_without_a_run_id_nothing_is_stored_or_credited(repo, monkeypatch):
    targets = [repo.test_file("a", "pass"), repo.test_file("b", "pass")]
    repo.commit()

    def refuse(*_args, **_kwargs):
        raise AssertionError("credit used without a run id")

    monkeypatch.setattr(leg_credit, "next_fire", refuse)
    monkeypatch.setattr(leg_credit, "for_run", refuse)
    for _ in range(2):
        result, ran = repo.fire(targets, run_id=None)
        assert result["status"] == "pass" and "credited_files" not in result
        assert sorted(ran) == ["a", "b"]
    assert not list(repo.root.rglob(leg_credit.STORE_FILE))


def test_the_leg_budget_is_unchanged():
    assert tlr.TEST_LEG_MINUTES_BUDGET == 9
