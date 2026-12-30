"""`--check` on every plan-status-transition verb: the apply's refusal and exit code, no write."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.plan_status_transition import main
from coordinator_core.testing import git_setup
from coordinator_core.ops.tests.test_plan_status_transition_wiring_refusal import _plan as _wiring_plan
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SPINE = (
    "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: First\n  change_kind: code-edit\n"
    "  surface: foo.py\n  disposition: {}\n```\n\n"
)
_SIZING = "state/sizings/s.yaml"
_HANDOFF = "state/handoffs/h.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), capture_output=True, text=True, check=True, timeout=30,
        **no_console_creationflags(),
    ).stdout


def _repo(root: Path, status: str, extra: str = "", spine: str = "coded") -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    files = {
        "plan.md": (
            f"---\ntitle: T\nstatus: {status}\ndeliverable_id: dlv-x\n"
            f"sizing_object: {_SIZING}\n{extra}---\n\n{_SPINE.format(spine)}Body.\n"
        ),
        "next.md": "---\ntitle: N\nstatus: draft\n---\n",
        _SIZING: "status: routed\nestimate:\n  tshirt: S\n",
        _HANDOFF: (
            "---\ntitle: H\nstatus: claimed\nkind: session-handoff\n"
            "deployment_state: in_flight\ndeliverable_id: dlv-x\n---\n"
        ),
    }
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root / "plan.md"


def _snapshot(root: Path) -> tuple:
    return (
        (root / "plan.md").read_bytes(),
        (root / _SIZING).read_bytes(),
        (root / _HANDOFF).read_bytes(),
        _git(root, "rev-parse", "HEAD"),
        _git(root, "status", "--porcelain"),
    )


def _run(argv: list, capsys) -> tuple:
    rc = main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


_REASON = ["--reason", "why"]
_FINDINGS = ["--findings", "state/review-trail/findings/f.yaml"]

# verb, extra argv, refused (status, frontmatter), accepted (status, frontmatter, spine)
_VERBS = [
    ("stamp-implemented", [], ("bogus", ""), ("executing", "", "coded")),
    ("stamp-superseded", ["--by", "next.md"], ("abandoned", ""), ("approved", "", "coded")),
    ("stamp-reopened", _REASON, ("implemented", ""), ("implemented", "", "open")),
    ("stamp-reviewed", [], ("implemented", ""), ("draft", "", "coded")),
    ("stamp-approved", [], ("superseded", ""), ("reviewed", "", "coded")),
    ("stamp-executing", [], ("abandoned", ""), ("approved", "", "coded")),
    ("stamp-review-verified", _FINDINGS, ("approved", ""), ("implemented", "", "coded")),
    ("stamp-blocked", _REASON, ("executing", ""), ("approved", "", "coded")),
    ("stamp-unblocked", [], ("executing", ""), ("blocked", "status_reason: x\n", "coded")),
    ("stamp-abandoned", _REASON, ("executing", ""), ("approved", "", "coded")),
    ("stamp-landed", _REASON, ("draft", ""), ("executing", "", "open")),
    ("stamp-deferred", _REASON, ("implemented", ""), ("executing", "", "open")),
    (
        "stamp-unstaled", [], ("deferred", "status_reason: later\n"),
        ("deferred", "status_reason: 'stale [from: draft]'\n", "coded"),
    ),
]
_IDS = [v[0] for v in _VERBS]


def _argv(verb: str, plan: Path, extra: list) -> list:
    root = plan.parent
    extra = [str(root / a) if a == "next.md" else a for a in extra]
    return [verb, "--plan", str(plan), *extra]


@pytest.mark.parametrize("verb, extra, refused, accepted", _VERBS, ids=_IDS)
def test_check_refuses_as_the_apply_does(tmp_path, capsys, verb, extra, refused, accepted):
    plan = _repo(tmp_path, *refused)
    argv = _argv(verb, plan, extra)
    before = _snapshot(tmp_path)

    check = _run([*argv, "--check"], capsys)
    assert _snapshot(tmp_path) == before
    apply = _run(argv, capsys)

    assert apply[0] != 0
    assert (check[0], check[2]) == (apply[0], apply[2])


@pytest.mark.parametrize("verb, extra, refused, accepted", _VERBS, ids=_IDS)
def test_check_of_an_accepted_apply_writes_nothing(tmp_path, capsys, verb, extra, refused, accepted):
    status, frontmatter, spine = accepted
    plan = _repo(tmp_path, status, frontmatter, spine)
    argv = _argv(verb, plan, extra)
    before = _snapshot(tmp_path)

    rc, out, _ = _run([*argv, "--check"], capsys)

    assert rc == 0
    assert "--check: would stamp" in out
    assert "commit" in out and "not evaluated" in out
    assert _snapshot(tmp_path) == before
    assert _run(argv, capsys)[0] in ((0, 2) if verb == "stamp-implemented" else (0,))
    assert not plan.exists() or plan.read_bytes() != before[0]


@pytest.mark.parametrize(
    "verb, extra, status",
    [
        ("stamp-superseded", ["--by", "next.md"], "superseded"),
        ("stamp-reviewed", [], "approved"),
        ("stamp-implemented", [], "deferred"),
    ],
)
def test_check_names_a_no_op(tmp_path, capsys, verb, extra, status):
    plan = _repo(tmp_path, status)
    before = _snapshot(tmp_path)

    rc, out, err = _run([*_argv(verb, plan, extra), "--check"], capsys)

    assert rc == 0
    assert out == ""
    assert "no-op" in err
    assert _snapshot(tmp_path) == before


def test_no_commit_no_cascade_check_reports_nothing_skipped(tmp_path, capsys):
    plan = _repo(tmp_path, "executing")

    rc, out, _ = _run(
        ["stamp-implemented", "--plan", str(plan), "--no-commit", "--no-cascade", "--check"], capsys
    )

    assert rc == 0
    assert "not evaluated" not in out


def test_check_still_refuses_an_argument_the_apply_refuses(tmp_path, capsys):
    plan = _repo(tmp_path, "approved")
    argv = ["stamp-unblocked", "--plan", str(plan), "--reason", "x"]

    check = _run([*argv, "--check"], capsys)

    assert check[0] == 1
    assert check == _run(argv, capsys)


@pytest.mark.parametrize(
    "frontmatter, expected",
    [
        ("close_out_last_partial: x\n", "would clear a stale close_out_last_partial marker"),
        ("", "no status change (\"implemented\"); cascade not evaluated"),
    ],
    ids=["stale-marker", "re-cascade"],
)
def test_check_of_a_no_flip_write_runs_none_of_it(tmp_path, capsys, frontmatter, expected):
    plan = _repo(tmp_path, "implemented", frontmatter)
    before = _snapshot(tmp_path)

    rc, out, _ = _run(["stamp-implemented", "--plan", str(plan), "--check"], capsys)

    assert rc == 0
    assert expected in out
    assert _snapshot(tmp_path) == before


def test_check_reports_a_dirty_frozen_plan_the_resume_refuses(tmp_path, capsys):
    plan = _repo(tmp_path, "approved")
    plan.write_text(plan.read_text(encoding="utf-8").replace("status: approved", "status: deferred"), encoding="utf-8")
    argv = ["stamp-implemented", "--plan", str(plan)]
    before = _snapshot(tmp_path)

    check = _run([*argv, "--check"], capsys)
    assert _snapshot(tmp_path) == before
    apply = _run(argv, capsys)

    assert apply[0] == 1
    assert (check[0], check[2]) == (apply[0], apply[2])


def test_check_leaves_a_stranded_flip_uncommitted(tmp_path, capsys):
    plan = _repo(tmp_path, "executing")
    plan.write_text(plan.read_text(encoding="utf-8").replace("status: executing", "status: implemented"), encoding="utf-8")
    before = _snapshot(tmp_path)

    rc, out, _ = _run(["stamp-implemented", "--plan", str(plan), "--check"], capsys)

    assert rc == 0
    assert "would commit the stranded" in out
    assert _snapshot(tmp_path) == before


def test_check_reports_the_live_foreign_holder_refusal(tmp_path, capsys, monkeypatch):
    plan = _repo(tmp_path, "approved")
    handoff = tmp_path / _HANDOFF
    handoff.write_text(
        handoff.read_text(encoding="utf-8").replace("status: claimed\n", "status: claimed\nclaimed_by: peer-sid\n"),
        encoding="utf-8",
    )
    _git(tmp_path, "commit", "-q", "-am", "claim")
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda sid, cwd=None: True)
    monkeypatch.setattr("coordinator_core.session.core.attributable_session_id", lambda cwd=None: "my-sid")
    argv = ["stamp-implemented", "--plan", str(plan)]

    check = _run([*argv, "--check"], capsys)
    apply = _run(argv, capsys)

    assert "peer-sid" in check[2]
    assert (check[0], check[2]) == (apply[0], apply[2])
    assert apply[0] == 1


def test_check_reports_the_wiring_refusal(tmp_path, capsys):
    plan = _wiring_plan(tmp_path, "wiring:\n  - id: a1\n    status: not_built\n")
    argv = ["stamp-implemented", "--plan", str(plan)]
    before = plan.read_bytes()

    check = _run([*argv, "--check"], capsys)
    assert plan.read_bytes() == before
    apply = _run(argv, capsys)

    assert "wiring: a1 not_built" in check[2]
    assert (check[0], check[2]) == (apply[0], apply[2])
    assert apply[0] == 1
