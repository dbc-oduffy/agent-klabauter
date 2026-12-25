"""Bash and tool writes agree on foreign repository and publish destinations."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import _write_bump_session_start as session_start
from coordinator_core.bash_guards import bump_foreign_repo_write as fg_guard
from coordinator_core.write_guards import bump_out_of_repo_tool_write as tool_guard

from coordinator_core.bash_guards._write_bump_message import DESTINATION_FOREIGN, DESTINATION_PUBLISH

from coordinator_core.bash_guards.tests.test_bump_outside_repo_write import (
    _clean_bump_env,  # noqa: F401 -- shared isolation fixture, autouse once imported.
)
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.guard_messages.testing import envelope_of


@pytest.fixture(autouse=True)
def _commit_advisory_off(monkeypatch):
    """These tests probe the bump with `git commit`; a cross-repo commit otherwise warns on stderr
    and returns None (040758b972, pinned in test_bump_foreign_repo_write_nested_scratch_clone)."""
    monkeypatch.setattr(fg_guard, "_CROSS_REPO_ADVISORY_VERBS", frozenset())
    monkeypatch.setattr(fg_guard, "out_of_repo_write_blocked", lambda: True)
    monkeypatch.setattr(tool_guard, "out_of_repo_write_blocked", lambda: True)


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _posix(p) -> str:
    return p.as_posix() if hasattr(p, "as_posix") else str(p).replace("\\", "/")


def _git(root: str, *args: str) -> None:
    git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, **no_console_creationflags())


def _init_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(str(root), "init", "-q")
    _git(str(root), "config", "user.email", "t@example.com")
    _git(str(root), "config", "user.name", "Test")
    (root / "README.md").write_text("init\n", encoding="utf-8")
    _git(str(root), "add", "README.md")
    _git(str(root), "commit", "-q", "-m", "init")
    return root


def _write_registry(reg_dir: Path, mirror_path: str | None = None, mirror_owner: str = "some-owner-em") -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    if mirror_path is None:
        return
    escaped = str(mirror_path).replace("\\", "\\\\")
    lines = [
        "[publish.mirrors.testmirror]",
        f'path = "{escaped}"',
        f'owner = "{mirror_owner}"',
    ]
    (reg_dir / "registry.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> dict:
    home = tmp_path / "home"
    home.mkdir()
    anchor = _init_repo(tmp_path, "anchor")
    reg_dir = tmp_path / "registry"
    session_id = f"sess-parity-{kind}"

    if kind == "publish_destination":
        target_repo = _init_repo(tmp_path, "mirror-target")
        _write_registry(reg_dir, mirror_path=str(target_repo))
        monkeypatch.setattr(applicability.publish_round, "live_round_mirrors", lambda: [target_repo])
        target_file = target_repo / "published.txt"
        expected = DESTINATION_PUBLISH
    elif kind == "foreign_source":
        target_repo = _init_repo(tmp_path, "foreign-target")
        _write_registry(reg_dir)
        target_file = target_repo / "sibling.txt"
        expected = DESTINATION_FOREIGN
    else:  # pragma: no cover -- guarded by the parametrize list below
        raise ValueError(kind)

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("HOME", str(home))
    session_start.write_session_start_record(session_id, launch_cwd=str(anchor))

    return {
        "kind": kind,
        "anchor": anchor,
        "target_repo": target_repo,
        "target_file": target_file,
        "session_id": session_id,
        "expected_destination_class": expected,
    }


@pytest.mark.parametrize("kind", ["publish_destination", "foreign_source"])
def test_ac8_bash_and_tool_surfaces_agree_on_destination_class(tmp_path, monkeypatch, kind):
    case = _build_case(tmp_path, monkeypatch, kind)
    anchor = case["anchor"]
    target_repo = case["target_repo"]
    target_file = case["target_file"]
    session_id = case["session_id"]

    assert applicability.bump_applies(session_id, cwd=str(anchor)) is True

    assert applicability.target_is_publish_destination(str(target_repo)) == (
        kind == "publish_destination"
    )

    # On author mode Bash consults the owner only for a publish destination.
    owner = Mock(wraps=fg_guard.publish_destination_owner)
    render = Mock(wraps=tool_guard.render_bump_message)
    monkeypatch.setattr(fg_guard, "publish_destination_owner", owner)
    monkeypatch.setattr(tool_guard, "render_bump_message", render)

    cmd = f"git -C {_posix(target_repo)} commit --allow-empty -m x"
    bash_result = _enveloped(fg_guard.check_bump_foreign_repo_write)(cmd, session_id, str(anchor), {})

    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(target_file)},
        "session_id": session_id,
        "cwd": str(anchor),
        "agent_id": "",
    }
    tool_result = _enveloped(tool_guard.check)(payload)

    assert bash_result is not None, f"{kind}: Bash-surface guard did not bump for {target_repo}"
    assert tool_result is not None, f"{kind}: tool-surface guard did not bump for {target_repo}"

    bash_decision = bash_result["hookSpecificOutput"]["permissionDecision"]
    tool_decision = tool_result["hookSpecificOutput"]["permissionDecision"]
    assert bash_decision == tool_decision == "deny"
    render.assert_called_once()
    assert render.call_args.kwargs["destination_class"] == case["expected_destination_class"]
    if kind == "publish_destination":
        owner.assert_called_once()
        assert Path(owner.call_args.args[0]).resolve() == target_repo.resolve()
    else:
        owner.assert_not_called()


# ---------------------------------------------------------------------------
# Lessons-outbox parity -- a SEPARATE, focused test rather than a fourth
# `_build_case` row. `_build_case`'s shared assertions (`bash_result is not
# None`, `tool_result is not None`) assume every row BUMPS; the
# lessons-outbox case is the opposite shape (both surfaces must stay
# SILENT), so contorting the shared row-builder/assertion block to also
# express "silent" would blur, not share, the fixture. See dispatch brief:
# "if it does not [accommodate cleanly], add a separate focused parity test
# rather than contorting the builder."
# ---------------------------------------------------------------------------


def test_lessons_outbox_write_silent_on_both_surfaces(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    anchor = _init_repo(tmp_path, "anchor")
    content_root = _init_repo(tmp_path, "coordinator-content-repo")
    reg_dir = tmp_path / "registry"
    _write_registry(reg_dir)
    session_id = "sess-parity-lessons-outbox"

    lessons_dir = content_root / "state" / "lessons-outbox"
    lessons_dir.mkdir(parents=True)
    lessons_file = lessons_dir / "some-lesson.yaml"
    lessons_file.write_text("id: x\n", encoding="utf-8")

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("HOME", str(home))
    session_start.write_session_start_record(session_id, launch_cwd=str(anchor))

    assert applicability.bump_applies(session_id, cwd=str(anchor)) is True

    cmd = f"echo hi > {_posix(lessons_file)}"
    bash_result = _enveloped(fg_guard.check_bump_foreign_repo_write)(cmd, session_id, str(anchor), {})
    assert bash_result is None, (
        "Bash surface bumped on a foreign-repo state/lessons-outbox write -- "
        "the parity gap this test exists to close."
    )

    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(lessons_file)},
        "session_id": session_id,
        "cwd": str(anchor),
        "agent_id": "",
    }
    tool_result = _enveloped(tool_guard.check)(payload)
    assert tool_result is None, "tool surface bumped on a foreign-repo state/lessons-outbox write"


# ---------------------------------------------------------------------------
# AC7 -- the `~/.claude` destination class C1 (docs/plans/2026-08-10-carve-
# claude-out-and-close-the-backslash-bypass.md) introduced via
# `target_is_under_claude_home`. A SEPARATE, focused test rather than a
# fourth `_build_case` row, for the same reason the lessons-outbox case
# above is separate: every `_build_case` row assumes the target BUMPS, but
# `~/.claude` is the opposite shape -- both surfaces must stay SILENT (no
# `permissionDecision` envelope at all), so there is no `destination_class`
# value to compare the way AC8 compares one. The parity this test enforces
# is therefore "identical silence, not merely `is not None`" -- both
# surfaces are exercised against the SAME `~/.claude` target and BOTH must
# return `None`, which is the same substance AC8's cross-surface comparison
# has for a class that fires (a divergence here would show up as one
# surface returning an envelope and the other staying silent, exactly the
# shape `b280d1116` fixed on the firing classes).
# ---------------------------------------------------------------------------


def _init_claude_home_repo(home: Path) -> Path:
    claude_home = home / ".claude"
    claude_home.mkdir()
    _git(str(claude_home), "init", "-q")
    _git(str(claude_home), "config", "user.email", "t@example.com")
    _git(str(claude_home), "config", "user.name", "Test")
    (claude_home / "README.md").write_text("init\n", encoding="utf-8")
    _git(str(claude_home), "add", "README.md")
    _git(str(claude_home), "commit", "-q", "-m", "init")
    return claude_home


def test_claude_home_write_silent_on_both_surfaces(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    anchor = _init_repo(tmp_path, "anchor")
    claude_home = _init_claude_home_repo(home)
    reg_dir = tmp_path / "registry"
    _write_registry(reg_dir)
    session_id = "sess-parity-claude-home"

    target_file = claude_home / "some-doctrine-file.md"

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("HOME", str(home))
    session_start.write_session_start_record(session_id, launch_cwd=str(anchor))

    assert applicability.bump_applies(session_id, cwd=str(anchor)) is True
    assert applicability.target_is_under_claude_home(str(target_file)) is True

    cmd = f"git -C {_posix(claude_home)} commit --allow-empty -m x"
    bash_result = _enveloped(fg_guard.check_bump_foreign_repo_write)(cmd, session_id, str(anchor), {})
    assert bash_result is None, (
        "foreign-repo Bash guard bumped a ~/.claude write -- the AC7 parity "
        "this test exists to hold."
    )

    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(target_file)},
        "session_id": session_id,
        "cwd": str(anchor),
        "agent_id": "",
    }
    tool_result = _enveloped(tool_guard.check)(payload)
    assert tool_result is None, (
        "tool guard bumped a ~/.claude write -- the AC7 parity this test "
        "exists to hold."
    )


def test_claude_home_env_call_site_consistency_under_injected_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    anchor = _init_repo(tmp_path, "anchor")
    claude_home = _init_claude_home_repo(home)
    reg_dir = tmp_path / "registry"
    _write_registry(reg_dir)
    session_id = "sess-parity-claude-home-env"

    target_file = claude_home / "some-doctrine-file.md"

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    session_start.write_session_start_record(session_id, launch_cwd=str(anchor))

    # HOME injected to a DIFFERENT directory than the one `claude_home` was
    # built under -- `target_is_under_claude_home` must now resolve `False`
    # everywhere, since none of the three checkers' `os.environ` disagrees
    # with any other's.
    monkeypatch.setenv("HOME", str(other_home))

    assert applicability.bump_applies(session_id, cwd=str(anchor)) is True
    assert applicability.target_is_under_claude_home(str(target_file)) is False

    cmd = f"git -C {_posix(claude_home)} commit --allow-empty -m x"
    bash_result = _enveloped(fg_guard.check_bump_foreign_repo_write)(cmd, session_id, str(anchor), {})
    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(target_file)},
        "session_id": session_id,
        "cwd": str(anchor),
        "agent_id": "",
    }
    tool_result = _enveloped(tool_guard.check)(payload)

    assert bash_result is not None, (
        "foreign-repo Bash guard stayed silent despite the injected HOME no "
        "longer matching claude_home -- would mask a cross-surface "
        "disagreement this probe exists to catch."
    )
    assert tool_result is not None, (
        "tool guard stayed silent despite the injected HOME no longer "
        "matching claude_home -- would mask a cross-surface disagreement "
        "this probe exists to catch."
    )
    bash_decision = bash_result["hookSpecificOutput"]["permissionDecision"]
    tool_decision = tool_result["hookSpecificOutput"]["permissionDecision"]
    assert bash_decision == tool_decision, (
        f"DIVERGENCE under injected HOME -- Bash surface carried "
        f"permissionDecision={bash_decision!r} but tool surface carried "
        f"{tool_decision!r} for the SAME ~/.claude target."
    )


def test_ordinary_foreign_write_still_bumps_on_both_surfaces(tmp_path, monkeypatch):
    """Sanity companion to the lessons-outbox exemption above -- an ORDINARY
    foreign-repo write (no `state/lessons-outbox` in its path) must still
    bump on both surfaces. Guards against an over-widened exemption
    accidentally silencing everything under a foreign repo."""
    home = tmp_path / "home"
    home.mkdir()
    anchor = _init_repo(tmp_path, "anchor")
    foreign_root = _init_repo(tmp_path, "foreign-target")
    reg_dir = tmp_path / "registry"
    _write_registry(reg_dir)
    session_id = "sess-parity-lessons-outbox-control"

    ordinary_file = foreign_root / "sibling.txt"

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("HOME", str(home))
    session_start.write_session_start_record(session_id, launch_cwd=str(anchor))

    assert applicability.bump_applies(session_id, cwd=str(anchor)) is True

    cmd = f"git -C {_posix(foreign_root)} commit --allow-empty -m x"
    bash_result = _enveloped(fg_guard.check_bump_foreign_repo_write)(cmd, session_id, str(anchor), {})
    assert bash_result is not None, "Bash surface failed to bump on an ordinary foreign-repo write"

    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(ordinary_file)},
        "session_id": session_id,
        "cwd": str(anchor),
        "agent_id": "",
    }
    tool_result = _enveloped(tool_guard.check)(payload)
    assert tool_result is not None, "tool surface failed to bump on an ordinary foreign-repo write"
