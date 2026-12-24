"""rm, unlink and a forced ln onto CLAUDE.md or AGENTS.md are denied like a write; reads and other files' removal are not."""

from __future__ import annotations

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import guard_doctrine_surface_bash_write as g
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.write_guards._doctrine_edit_sentinel import SENTINEL_BASENAME

NAMES = ["CLAUDE.md", "AGENTS.md"]

DENIED_ROWS = [
    "rm {X}",
    "rm -f {X}",
    "rm -rf ./{X}",
    "rm -- {X}",
    "rm other {X}",
    "rm {X} other",
    "sudo rm {X}",
    "command rm {X}",
    "env FOO=1 rm {X}",
    "FOO=1 rm {X}",
    "/bin/rm {X}",
    "cat {X}; rm {X}",
    "cd sub && rm {X}",
    "unlink {X}",
    "ln -sf a {X}",
    "ln -fs a {X}",
    "ln -f a {X}",
    "ln -s -f a {X}",
    "ln --force -s a {X}",
]

ALLOWED_ROWS = [
    "cat {X}",
    "grep rm {X}",
    "cat {X}; rm other",
    "rm other # {X}",
    "ln -s {X} other",
    "ln -sf {X} other",
    "git log -- {X}",
    "ls {X}",
    "rm my_{X}",
    "rm docs/not-{X}.bak",
    "echo 'rm {X}'",
]


def _ids(name: str):
    return g._governed_identifiers_lower([name])


@pytest.fixture(autouse=True)
def _gate_default(monkeypatch):
    monkeypatch.delenv("MACHINE_LOCAL_COORDINATOR_FEATURE_DOCTRINE_EDIT_GATE", raising=False)
    for _guard in ("EDITS", "BASH-WRITE"):  # the shipped default is warn; these rows test the operator's strict level
        monkeypatch.setenv(f"MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-{_guard}", "strict")
    machine_profile.reset_cache()
    yield
    machine_profile.reset_cache()


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    for n in NAMES:
        (tmp_path / n).write_text("x")
    return tmp_path


def _payload(cmd, repo, **extra):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(repo), **extra}


def _denied(result) -> bool:
    envelope = envelope_of(result)
    return bool(envelope) and envelope["hookSpecificOutput"].get("permissionDecision") == "deny"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("row", DENIED_ROWS)
def test_removal_row_is_denied_by_the_predicate(row, name):
    assert g.is_denied_bash_write(row.format(X=name), _ids(name)) is True


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("row", ALLOWED_ROWS)
def test_read_and_unrelated_row_is_allowed_by_the_predicate(row, name):
    assert g.is_denied_bash_write(row.format(X=name), _ids(name)) is False


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("row", DENIED_ROWS)
def test_check_at_defaults_denies_removal_of_an_existing_file(row, name, repo):
    cmd = row.format(X=name)
    assert _denied(g._class_write_denied(cmd, {}, str(repo)))
    assert _denied(g.check(_payload(cmd, repo), None))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("row", ALLOWED_ROWS)
def test_check_at_defaults_allows_reads_and_unrelated_rows(row, name, repo):
    assert g.check(_payload(row.format(X=name), repo), None) is None


@pytest.mark.parametrize("name", NAMES)
def test_removal_of_a_missing_file_is_admitted(name, tmp_path):
    (tmp_path / ".git").mkdir()
    assert g._class_write_denied(f"rm {name}", {}, str(tmp_path)) == ""
    assert g.check(_payload(f"rm {name}", tmp_path), None) is None


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("cmd", ["rm {X}", "unlink {X}", "ln -sf a {X}"])
def test_fresh_approval_admits_each_removal_for_the_em(cmd, name, repo):
    (repo / ".git" / SENTINEL_BASENAME).write_text("")
    result = g.check(_payload(cmd.format(X=name), repo), None)
    assert result is not None and not _denied(result)
    assert "permissionDecision" not in result["hookSpecificOutput"]


@pytest.mark.parametrize("name", NAMES)
def test_approval_is_looked_up_in_the_operands_repo(name, repo, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    (elsewhere / ".git").mkdir()
    (repo / ".git" / SENTINEL_BASENAME).write_text("")
    # trap: shlex consumes `\`, so str(WindowsPath) no longer ends in the doctrine basename.
    cmd = f"rm {(repo / name).as_posix()}"
    result = g.check(_payload(cmd, elsewhere), None)
    assert result is not None and "permissionDecision" not in result["hookSpecificOutput"]
    (repo / ".git" / SENTINEL_BASENAME).unlink()
    assert _denied(g.check(_payload(cmd, elsewhere), None))


@pytest.mark.parametrize("name", NAMES)
def test_dispatched_caller_stays_denied_with_an_approval(name, repo):
    (repo / ".git" / SENTINEL_BASENAME).write_text("")
    assert _denied(g.check(_payload(f"rm {name}", repo, agent_id="a"), None))


def test_sizing_store_and_governed_manifest_verdicts_are_unchanged():
    ids = g._governed_identifiers_lower(["docs/wiki/governed-note.md"])
    assert g.is_denied_bash_write("rm docs/wiki/governed-note.md", ids) is False
    assert g.is_denied_bash_write("unlink docs/wiki/governed-note.md", ids) is False
    assert g.is_denied_bash_write("ln -sf a docs/wiki/governed-note.md", ids) is False
    assert g.is_denied_bash_write("rm CLAUDE.md", ids) is False
    assert g._sizing_write_denied("rm state/sizings/x.yaml") is False
    assert g._sizing_write_denied("ln -sf a state/sizings/x.yaml") is False


@pytest.fixture(autouse=True)
def _strict_doctrine_level(monkeypatch: pytest.MonkeyPatch) -> None:
    """Doctrine guards read only their own per-guard level (default warn); these tests assert the deny."""
    from coordinator_core import machine_profile

    for name in ("EDITS", "BASH-WRITE"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-" + name, "strict")
    machine_profile.reset_cache()
