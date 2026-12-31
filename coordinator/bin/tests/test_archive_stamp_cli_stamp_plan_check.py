"""`--check` on `archive-stamp-cli`'s two plan verbs: the apply's refusal and exit code, no write."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_CLI_PATH = Path(__file__).resolve().parent.parent / "archive-stamp-cli.py"
_spec = importlib.util.spec_from_file_location("archive_stamp_cli_stamp_plan_check_test", _CLI_PATH)
_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_cli)

_PLAN = (
    "---\ntitle: T\nstatus: {status}\n---\n\n## Tasks\n\n```yaml plan-tasks\n- id: C7\n"
    "  title: First\n  change_kind: code-edit\n  surface: foo.py\n  disposition: {row}\n```\n"
)
_VERBS = ["stamp-plan-implemented", "stamp-plan-superseded"]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), capture_output=True, text=True, check=True, timeout=30,
        **no_console_creationflags(),
    ).stdout


def _repo(root: Path, status: str, row: str = "coded") -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "plan.md").write_text(_PLAN.format(status=status, row=row), encoding="utf-8")
    (root / "next.md").write_text("---\ntitle: N\nstatus: draft\n---\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root / "plan.md"


def _argv(verb: str, plan: Path) -> list:
    argv = [verb, str(plan)]
    if verb == "stamp-plan-superseded":
        argv += ["--by", str(plan.parent / "next.md")]
    return argv


def _snapshot(plan: Path) -> tuple:
    root = plan.parent
    return plan.read_bytes(), _git(root, "rev-parse", "HEAD"), _git(root, "status", "--porcelain")


def _run(argv: list, capsys) -> tuple:
    rc = _cli.main(list(argv))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


@pytest.mark.parametrize("verb, status", zip(_VERBS, ["bogus", "abandoned"]), ids=_VERBS)
def test_check_refuses_as_the_apply_does(tmp_path, capsys, verb, status):
    plan = _repo(tmp_path, status)
    before = _snapshot(plan)

    check = _run([*_argv(verb, plan), "--check"], capsys)
    assert _snapshot(plan) == before
    apply = _run(_argv(verb, plan), capsys)

    assert apply[0] != 0 and apply[2]
    assert (check[0], check[2]) == (apply[0], apply[2])


def test_check_refuses_open_spine_rows_by_name(tmp_path, capsys):
    plan = _repo(tmp_path, "executing", row="open")
    argv = _argv("stamp-plan-implemented", plan)
    before = _snapshot(plan)

    check = _run([*argv, "--check"], capsys)
    assert _snapshot(plan) == before
    apply = _run(argv, capsys)

    assert check[0] == 1 and "still open: C7" in check[2]
    assert check == apply


@pytest.mark.parametrize("verb", _VERBS)
def test_check_of_an_accepted_plan_writes_nothing(tmp_path, capsys, verb):
    plan = _repo(tmp_path, "executing")
    before = _snapshot(plan)

    rc, out, _ = _run([*_argv(verb, plan), "--check"], capsys)

    assert rc == 0
    assert "would stamp" in out
    assert _snapshot(plan) == before


@pytest.mark.parametrize(
    "verb, flags",
    [
        ("stamp-plan-implemented", ["--prose", "p"]),
        ("stamp-plan-superseded", ["--by", "next.md"]),
    ],
)
@pytest.mark.parametrize("check_first", [True, False], ids=["before", "after"])
def test_check_position_among_flags(monkeypatch, capsys, verb, flags, check_first):
    calls = []

    class _Engine:
        def cs_stamp_plan_implemented(self, plan_path, **kwargs):
            calls.append(kwargs.get("check", False))
            return 0

        def cs_stamp_plan_superseded(self, plan_path, by, check=False):
            calls.append(check)
            return 0

    monkeypatch.setattr(_cli, "_import_module", _Engine)
    ordered = ["--check", *flags] if check_first else [*flags, "--check"]

    assert _run([verb, "plan.md", *ordered], capsys)[0] == 0
    assert calls == [True]


@pytest.mark.parametrize("verb", _VERBS)
def test_unknown_flag_after_check_is_refused(monkeypatch, capsys, verb):
    monkeypatch.setattr(_cli, "_import_module", lambda: pytest.fail("engine reached"))

    rc, _, err = _run([verb, "plan.md", "--check", "--bogus"], capsys)

    assert rc == 2
    assert "unrecognized option --bogus" in err
