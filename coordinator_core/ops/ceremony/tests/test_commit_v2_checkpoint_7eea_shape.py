"""A 0-row checkpoint through `ceremony.commit_v2` lands no product code (the 7eea5e891a shape)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_v2

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
_PLAN = "docs/plans/p.md"
_RELAY = "coordinator/bin/lib/claude_author_control/relay_windows.py"
_BAR = "coordinator/bin/_unimatrix/conpty_bar.py"
_OTHER = "src/unrelated.py"
_STATE = "state/note.md"


def _git(repo, *args):
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **_NOWIN
    ).stdout.strip()


def _w(path, text) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _plan_text() -> str:
    body = (
        f"- id: C1\n  title: T1\n  disposition: open\n  writes:\n    - {_RELAY}\n"
        f"- id: C2\n  title: T2\n  disposition: open\n  writes:\n    - {_RELAY}\n    - {_BAR}\n"
    )
    return f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "work/p")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "commit.gpgsign", "false")
    _w(r / "seed.txt", "x\n")
    _w(r / _PLAN, _plan_text())
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _withhold(monkeypatch, held: str) -> None:
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda root, message, sid: "run1")

    def own_blobs(root, run_id, paths, message, reasons):
        reasons[held] = "no write-time print of this run"
        return {}, [held]

    monkeypatch.setattr(checkpoint_hunks, "checkpoint_own_blobs", own_blobs)


def _message(repo, subject: str) -> str:
    base = _git(repo, "rev-parse", "HEAD")
    return f"{subject}\n\nCheckpoint-Plan: {_PLAN}\nCheckpoint-Base: {base}\n"


def test_every_row_withheld_lands_no_product_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """7eea shape: the relay is withheld, every named row declares it, the bar is staged."""
    _withhold(monkeypatch, _RELAY)
    for p in (_RELAY, _BAR):
        _w(repo / p, "row\n")
    head = _git(repo, "rev-parse", "HEAD")

    out = commit_v2._handler(
        {"paths": [_RELAY, _BAR], "message": _message(repo, "checkpoint(wave 0): 2 rows — C1, C2")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is False and out.get("nothing_to_commit") is True, out
    assert _BAR in out["checkpoint_withheld_paths"] and _RELAY in out["checkpoint_withheld_paths"]
    assert out["checkpoint_withheld_reasons"][_BAR] == "0-row checkpoint lands no product code"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_zero_row_message_with_an_unrelated_product_path_lands_nothing(repo) -> None:
    _w(repo / _OTHER, "row\n")
    head = _git(repo, "rev-parse", "HEAD")

    out = commit_v2._handler(
        {"paths": [_OTHER], "message": _message(repo, "checkpoint(wave 0): 0 rows — (none)")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is False and out.get("nothing_to_commit") is True, out
    assert out["checkpoint_withheld_paths"] == [_OTHER]
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_zero_row_checkpoint_still_lands_its_process_path(repo) -> None:
    _w(repo / _OTHER, "row\n")
    _w(repo / _STATE, "note\n")

    out = commit_v2._handler(
        {"paths": [_OTHER, _STATE], "message": _message(repo, "checkpoint(wave 0): 0 rows — (none)")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is True, out
    landed = _git(repo, "show", "--name-only", "--format=", out["sha"]).split()
    assert _STATE in landed and _OTHER not in landed
    assert out["checkpoint_withheld_paths"] == [_OTHER]
    assert f"Checkpoint-Withheld: {_OTHER}" in _git(repo, "log", "-1", "--format=%B", out["sha"])


def test_a_checkpoint_naming_a_row_still_lands_product(repo) -> None:
    _w(repo / _BAR, "row\n")

    out = commit_v2._handler(
        {"paths": [_BAR], "message": _message(repo, "checkpoint(wave 0): 1 row — C2")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is True, out
    assert _BAR in _git(repo, "show", "--name-only", "--format=", out["sha"]).split()


def test_a_zero_row_checkpoint_with_a_head_equal_product_path_lands_only_process(repo) -> None:
    _w(repo / _OTHER, "same\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add other")
    _w(repo / _STATE, "note\n")

    out = commit_v2._handler(
        {"paths": [_OTHER, _STATE], "message": _message(repo, "checkpoint(wave 0): 0 rows — (none)")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is True, out
    landed = _git(repo, "show", "--name-only", "--format=", out["sha"]).split()
    assert landed == [_STATE]


def _sizing_rel() -> str:
    from coordinator_core.session import record_homes

    return f"{record_homes.home_rel('sizings')}/s.yaml"


def _abs_gate(repo, rel: str, text: str):
    from coordinator_core.ops.ceremony import commit_gates

    return commit_gates.abs_path_citation_gate(repo, [rel], lambda p: text.encode("utf-8"))


def test_a_sizing_yaml_absolute_path_inside_a_verbatim_quote_field_passes(repo) -> None:
    rel = _sizing_rel()
    text = "intent: |\n  see /Users/example-operator/x/file.py for context\nother: 1\n"

    assert _abs_gate(repo, rel, text).passed is True


def test_a_sizing_yaml_absolute_path_in_a_non_quote_field_is_still_refused(repo) -> None:
    rel = _sizing_rel()
    text = "intent: |\n  quoted /Users/example-operator/x/file.py\nnotes: /Users/example-operator/y/other.py\n"

    out = _abs_gate(repo, rel, text)

    assert out.passed is False
    assert [d.split(" ")[0].rsplit(":", 1)[1] for d in out.diagnostics] == ["3"], out.diagnostics


def test_paths_equal_to_head_reads_a_head_identical_path_as_same(repo) -> None:
    _w(repo / _OTHER, "same\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add other")

    assert commit_v2._paths_equal_to_head(repo, [_OTHER]) == {_OTHER}


def test_paths_equal_to_head_fails_safe_when_head_is_unreadable(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state

    _w(repo / _OTHER, "same\n")

    def boom(root, paths):
        raise RuntimeError("unreadable HEAD")

    monkeypatch.setattr(git_state, "head_blobs", boom)

    assert commit_v2._paths_equal_to_head(repo, [_OTHER]) == set()


def test_paths_equal_to_head_fails_safe_on_a_non_sha1_object_id(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state

    _w(repo / _OTHER, "same\n")
    monkeypatch.setattr(git_state, "head_blobs", lambda root, paths: {_OTHER: ("100644", "f" * 64)})

    assert commit_v2._paths_equal_to_head(repo, [_OTHER]) == set()


_RELAY_HEAD = "class ConPtyRelay:\n    def __init__(self, cmd):\n        self.cmd = cmd\n"
_RELAY_LIVE = "class ConPtyRelay:\n    def __init__(self, cmd, reserve_rows=0):\n        self.cmd = cmd\n"
_BAR_HEAD = "def launch(cmd):\n    return cmd\n"
_BAR_LIVE = (
    "def launch(cmd):\n"
    "    from claude_author_control import relay_windows as rw\n"
    "    return rw.ConPtyRelay(cmd, reserve_rows=1)\n"
)


def _seed_relay_and_bar(repo) -> None:
    _w(repo / _RELAY, _RELAY_HEAD)
    _w(repo / _BAR, _BAR_HEAD)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "relay and bar at HEAD")
    _w(repo / _RELAY, _RELAY_LIVE)
    _w(repo / _BAR, _BAR_LIVE)


def _three_row_plan(repo) -> None:
    body = (
        f"- id: C1\n  title: T1\n  disposition: open\n  writes:\n    - {_RELAY}\n"
        f"- id: C2\n  title: T2\n  disposition: open\n  writes:\n    - {_BAR}\n"
        f"- id: C3\n  title: T3\n  disposition: open\n  writes:\n    - {_OTHER}\n"
    )
    _w(repo / _PLAN, f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "three rows")


def test_a_carried_row_calling_a_withheld_rows_new_keyword_is_held_with_it(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """7eea shape at >=1 row: the bar's row is carried, the relay's row withheld; the bar waits and names reserve_rows."""
    _three_row_plan(repo)
    _seed_relay_and_bar(repo)
    _w(repo / _OTHER, "row\n")
    _withhold(monkeypatch, _RELAY)

    out = commit_v2._handler(
        {"paths": [_RELAY, _BAR, _OTHER], "message": _message(repo, "checkpoint(wave 0): 1 row — C3")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is True, out
    landed = _git(repo, "show", "--name-only", "--format=", out["sha"]).split()
    assert _BAR not in landed and _RELAY not in landed and _OTHER in landed
    assert {_RELAY, _BAR} <= set(out["checkpoint_withheld_paths"])
    why = out["checkpoint_withheld_reasons"][_BAR]
    assert "reserve_rows" in why and _RELAY in why, why


def test_a_carried_row_not_using_the_withheld_keyword_still_lands(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _three_row_plan(repo)
    _seed_relay_and_bar(repo)
    _w(repo / _BAR, _BAR_HEAD + "\n\ndef other():\n    return 1\n")
    _withhold(monkeypatch, _RELAY)

    out = commit_v2._handler(
        {"paths": [_RELAY, _BAR], "message": _message(repo, "checkpoint(wave 0): 1 row — C2")},
        repo_root=repo / ".git",
    )

    assert out["committed"] is True, out
    landed = _git(repo, "show", "--name-only", "--format=", out["sha"]).split()
    assert _BAR in landed and _RELAY not in landed
