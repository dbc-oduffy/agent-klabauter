"""test_leg_run settles a red that is green at base and red at committed HEAD as pre_existing when no head_sha is given."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
RED = "tests/test_importer.py::test_uses_value"


def _git(repo: Path, *args: str) -> str:
    out = git_setup.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


def _commit(root: Path, text: str, message: str) -> str:
    (root / "pkg" / "mod.py").write_text(text, encoding="utf-8")
    _git(root, "commit", "-q", "-a", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def landing(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_importer.py").write_text(
        "from pkg import mod\n\ndef test_uses_value():\n    assert mod.VALUE == 1\n", encoding="utf-8")
    (root / "tests" / "test_unrelated.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root, _git(root, "rev-parse", "HEAD")


def _main(argv: list[str], out: Path) -> dict:
    cut = argv.index("--")
    tlr.main([*argv[:cut], "--out", str(out), *argv[cut:]])
    return json.loads(out.read_text(encoding="utf-8"))


def test_settle_keeps_a_red_blocking_when_no_base_can_be_measured(landing, tmp_path):
    root, base = landing
    _commit(root, "VALUE = 2\n", "foreign break")

    data = _main(["--base-sha", base, "--", "tests/test_importer.py"], tmp_path / "o.json")

    assert data["failing"] == [RED]
    assert data["pre_existing"] == []
    assert data["unverified_at_base"] == [RED]


def test_current_head_is_none_when_head_is_the_base_and_the_head_when_it_moved(landing):
    root, base = landing
    assert tlr._current_head(base, str(root)) is None
    moved = _commit(root, "VALUE = 2\n", "foreign break")
    assert tlr._current_head(base, str(root)) == moved


def test_touched_leg_does_not_excuse_a_red_with_an_unmeasured_base(landing, tmp_path):
    root, base = landing
    post = _commit(root, "VALUE = 2\n", "candidate")
    _git(root, "checkout", "-q", "-b", "peer", base)
    _commit(root, "VALUE = 2\n", "peer landed the same break")

    data = _main(["--base-sha", base, "--head-sha", post, "--touched", "pkg/mod.py", "--", "tests/test_unrelated.py"],
                 tmp_path / "o.json")

    assert data["new_red"] == [RED]
    assert RED not in data["pre_existing"]
    assert data["status_after"] == "fail"


def test_touched_leg_keeps_blocking_when_head_carries_the_candidate(landing, tmp_path):
    root, base = landing
    post = _commit(root, "VALUE = 2\n", "candidate")
    _commit(root, "VALUE = 2\n# later\n", "descendant of the candidate")

    data = _main(["--base-sha", base, "--head-sha", post, "--touched", "pkg/mod.py", "--", "tests/test_unrelated.py"],
                 tmp_path / "o.json")

    assert data["new_red"] == [RED]
    assert data["status_after"] == "fail"
