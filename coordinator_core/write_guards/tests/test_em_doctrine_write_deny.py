"""An EM Edit/Write to a CLAUDE.md-class or rules file is denied naming the doctrine-edit sentinel, and admitted when a fresh one is present."""

from __future__ import annotations

import os
import time

import pytest

from coordinator_core import machine_profile
from coordinator_core.write_guards import _doctrine_edit_sentinel as sentinel
from coordinator_core.write_guards import guard_doctrine_surface_edits as guard
from pathlib import Path

_SUBAGENT = {"agent_id": "run-1", "agent_type": "executor"}


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    (home / ".claude" / "rules").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("# doctrine\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# doctrine\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(guard, "_git_root", lambda: str(repo))
    monkeypatch.setattr(guard, "read_content_root", lambda: None)
    monkeypatch.setattr(sentinel, "read_content_root", lambda: None)
    monkeypatch.setattr(guard, "gem_admitted", lambda *a, **k: False)
    monkeypatch.setattr(guard, "feature_enabled", lambda name: True)
    monkeypatch.setattr(
        guard, "compute_repo_identity_gate", lambda *a, **k: {"verdict": "MATCH", "message": ""}
    )
    monkeypatch.setattr(guard, "_write_repo_identity_advisory_log", lambda *a, **k: None)
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: "strict")
    guard._content_root_memo.clear()
    yield repo, home
    guard._content_root_memo.clear()


def _edit(target, repo, **extra):
    return {
        "tool_name": "Edit",
        "session_id": "sess-1",
        "cwd": str(repo),
        "tool_input": {"file_path": str(target), "old_string": "doctrine", "new_string": "rule"},
        **extra,
    }


def _touch_sentinel(repo, age: int = 0) -> None:
    path = repo / ".git" / sentinel.SENTINEL_BASENAME
    path.write_text("", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


def _targets(repo, home):
    return {
        "claude_md": repo / "CLAUDE.md",
        "agents_md": repo / "AGENTS.md",
        "rules": home / ".claude" / "rules" / "x.md",
    }


@pytest.mark.parametrize("kind", ["claude_md", "agents_md", "rules"])
def test_em_edit_without_sentinel_is_denied_naming_the_route(box, kind) -> None:
    repo, home = box
    target = _targets(repo, home)[kind]
    target.write_text("# doctrine\n", encoding="utf-8")
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert sentinel.DENY_REASON in out["permissionDecisionReason"]
    assert ".coordinator-doctrine-edit-approved" in out["permissionDecisionReason"]


@pytest.mark.parametrize("kind", ["claude_md", "agents_md", "rules"])
def test_em_edit_at_the_warn_default_is_allowed_with_an_advisory(box, monkeypatch, kind) -> None:
    repo, home = box
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: "warn")
    target = _targets(repo, home)[kind]
    target.write_text("# doctrine\n", encoding="utf-8")
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    assert out["additionalContext"].startswith("Advisory: ")


@pytest.mark.parametrize("level", ["strict", "warn", "off"])
def test_subagent_edit_is_denied_at_every_level(box, monkeypatch, level) -> None:
    repo, _home = box
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: level)
    out = guard.check(_edit(repo / "CLAUDE.md", repo, **_SUBAGENT))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


@pytest.mark.parametrize("kind", ["claude_md", "agents_md", "rules"])
def test_em_edit_with_fresh_sentinel_is_admitted(box, kind) -> None:
    repo, home = box
    target = _targets(repo, home)[kind]
    target.write_text("# doctrine\n", encoding="utf-8")
    _touch_sentinel(repo)
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert "permissionDecision" not in out


@pytest.mark.parametrize("kind", ["claude_md", "agents_md", "rules"])
def test_stale_sentinel_does_not_admit(box, kind) -> None:
    repo, home = box
    target = _targets(repo, home)[kind]
    target.write_text("# doctrine\n", encoding="utf-8")
    _touch_sentinel(repo, age=sentinel.FRESH_SECONDS + 60)
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


@pytest.mark.parametrize("kind", ["claude_md", "agents_md", "rules"])
def test_stale_sentinel_is_deleted_by_the_guard(box, kind) -> None:
    repo, home = box
    target = _targets(repo, home)[kind]
    target.write_text("# doctrine\n", encoding="utf-8")
    _touch_sentinel(repo, age=sentinel.FRESH_SECONDS + 60)
    guard.check(_edit(target, repo))
    assert not (repo / ".git" / sentinel.SENTINEL_BASENAME).exists()


def test_fresh_sentinel_survives_the_check_and_names_its_expiry(box) -> None:
    repo, _home = box
    _touch_sentinel(repo, age=60)
    assert sentinel.sentinel_present(str(repo))
    assert (repo / ".git" / sentinel.SENTINEL_BASENAME).exists()
    expected = time.strftime("%H:%M", time.localtime(time.time() - 60 + sentinel.FRESH_SECONDS))
    assert sentinel.admit_until(str(repo)) == expected


def test_failed_unlink_of_a_stale_sentinel_never_admits(box, monkeypatch) -> None:
    repo, _home = box
    _touch_sentinel(repo, age=sentinel.FRESH_SECONDS + 60)

    def _boom(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", _boom)
    assert sentinel.sentinel_present(str(repo)) is False


def test_admit_until_is_none_without_a_sentinel(box) -> None:
    repo, _home = box
    assert sentinel.admit_until(str(repo)) is None
    _touch_sentinel(repo)
    assert sentinel.admit_until(str(repo)) is not None


def test_deny_reason_says_the_sentinel_disarms_itself() -> None:
    assert "30 minutes" in sentinel.DENY_REASON
    assert "removes itself" in sentinel.DENY_REASON
    assert "Nothing to clean up" in sentinel.DENY_REASON


def test_write_creating_a_new_rules_file_is_denied(box) -> None:
    repo, home = box
    target = home / ".claude" / "rules" / "new.md"
    payload = {
        "tool_name": "Write",
        "session_id": "sess-1",
        "cwd": str(repo),
        "tool_input": {"file_path": str(target), "content": "rule\n"},
    }
    assert guard.check(payload)["hookSpecificOutput"]["permissionDecision"] == "deny"


NAMES = ["CLAUDE.md", "AGENTS.md"]


@pytest.mark.parametrize("name", NAMES)
def test_first_time_create_of_missing_doctrine_file_stays_admitted(box, name) -> None:
    repo, _home = box
    payload = {
        "tool_name": "Write",
        "session_id": "sess-1",
        "cwd": str(repo),
        "tool_input": {"file_path": str(repo / name), "content": "x"},
    }
    (repo / name).unlink()
    assert guard.check(payload) is None


@pytest.mark.parametrize("name", NAMES)
def test_subagent_doctrine_edit_is_denied_even_with_the_sentinel(box, name) -> None:
    repo, _home = box
    _touch_sentinel(repo)
    out = guard.check(_edit(repo / name, repo, **_SUBAGENT))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert "dispatched agent may not edit CLAUDE.md or AGENTS.md" in out["permissionDecisionReason"]


@pytest.mark.parametrize("name", NAMES)
def test_home_copy_is_denied_and_sentinel_admits(box, name) -> None:
    repo, home = box
    target = home / ".claude" / name
    target.write_text("# doctrine\n", encoding="utf-8")
    assert guard.check(_edit(target, repo))["hookSpecificOutput"]["permissionDecision"] == "deny"
    _touch_sentinel(repo)
    assert "permissionDecision" not in guard.check(_edit(target, repo))["hookSpecificOutput"]


@pytest.mark.parametrize("name", NAMES)
def test_global_doctrine_copy_is_denied(box, monkeypatch, tmp_path, name) -> None:
    repo, _home = box
    doe = tmp_path / "doe"
    (doe / "global-doctrine").mkdir(parents=True)
    target = doe / "global-doctrine" / name
    target.write_text("# doctrine\n", encoding="utf-8")
    monkeypatch.setattr(guard, "read_content_root", lambda: str(doe))
    guard._content_root_memo.clear()
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


@pytest.mark.parametrize("name", NAMES)
def test_foreign_repo_root_copy_is_denied(box, tmp_path, name) -> None:
    repo, _home = box
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    target = other / name
    target.write_text("# doctrine\n", encoding="utf-8")
    out = guard.check(_edit(target, repo))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


@pytest.mark.parametrize("name", NAMES)
def test_nested_doctrine_copy_is_denied_by_the_shared_predicate(box, name) -> None:
    repo, _home = box
    nested = repo / "sub" / name
    nested.parent.mkdir()
    nested.write_text("# doctrine\n", encoding="utf-8")
    assert guard.check(_edit(nested, repo))["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_name_merely_ending_in_agents_md_is_not_governed(box) -> None:
    repo, _home = box
    other = repo / "MY-AGENTS.md"
    other.write_text("# doctrine\n", encoding="utf-8")
    assert guard.check(_edit(other, repo)) is None


def test_a_file_outside_every_protected_surface_is_untouched(box) -> None:
    repo, home = box
    other = home / ".claude" / "notes.md"
    other.write_text("x", encoding="utf-8")
    assert guard.check(_edit(other, repo)) is None


@pytest.mark.parametrize("level", ["off", "warn", "strict"])
@pytest.mark.parametrize("approved", [False, True])
def test_subagent_rules_file_edit_is_denied_at_every_level_and_with_the_sentinel(box, monkeypatch, level, approved) -> None:
    repo, home = box
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: level)
    if approved:
        _touch_sentinel(repo)
    out = guard.check(_edit(_targets(repo, home)["rules"], repo, **_SUBAGENT))
    assert (out or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("level", ["off", "warn", "strict"])
@pytest.mark.parametrize("aggregate", [False, True])
def test_subagent_rules_file_edit_is_denied_through_the_whole_chain(box, monkeypatch, level, aggregate) -> None:
    from coordinator_core.write_guards import engine

    repo, home = box
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: level)
    for target in _targets(repo, home).values():
        out = engine.evaluate(_edit(target, repo, **_SUBAGENT), aggregate=aggregate)
        assert isinstance(out, dict), (target, out)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", target


def test_em_rules_file_edit_stays_advisory_through_the_whole_chain(box, monkeypatch) -> None:
    from coordinator_core.write_guards import engine

    repo, home = box
    monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: "warn")
    out = engine.evaluate(_edit(_targets(repo, home)["rules"], repo))
    assert (out or {}).get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
