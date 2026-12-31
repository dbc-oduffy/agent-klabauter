"""The cross-repo write bump stands down where its premise is false.

WHY. Measured on a managed remote container, 2026-09-05: the session holds a
closed set of repos by explicit grant, coordinator is not installed, and no
other agent runs on the box. The "foreign" repo is one this same session was
handed and is the only writer of. Denying that write protects nobody -- while
the alternative doctrine offers (send a cross-repo memo) has no reader on that
host either. So the guard forbade the only correct move while leaving the
incorrect one available, inverting the north star it exists to serve.

WHAT MUST NOT DRIFT, and each of these is a separate way to get the fix wrong:

  1. Standing down is NOT auto-approving. The advisory envelope carries no
     `permissionDecision`, so the ordinary permission prompt still happens.
     Returning `allow` here would be MORE permissive than deleting the guard.
  2. Standing down is NOT silent. A block leaves evidence by stopping the
     world; a warning scrolls past. Without the audit line, "permissive and
     warn" degrades to "permissive" and the boundary stops existing rather
     than becoming advisory.
  3. On a real fleet machine NOTHING changes. A stand-down that leaks into a
     workstation is a deleted guard wearing a warning's clothes.
"""

from __future__ import annotations

import pytest

from coordinator_core import environment
from coordinator_core.bash_guards import bump_foreign_repo_write as guard
from coordinator_core.bash_guards.tests.test_bump_foreign_repo_write import (
    _repo_template,  # noqa: F401 -- autouse fixture `repos`/`_init_repo` copy from
    _commit_advisory_off,  # noqa: F401 -- autouse fixture reused
    _posix,
    _set_anchor,
    repos,  # noqa: F401 -- reused fixture: anchor repo + foreign sibling repo.
)
from coordinator_core.bash_guards.tests.test_bump_outside_repo_write import (
    _clean_bump_env,  # noqa: F401 -- reused fixture, the isolation both guards' suites need.
)
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


@pytest.fixture()
def fleet_machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A durable host with coordinator installed — the environment every line
    of this guard was written for."""
    home = tmp_path / "settings-home"
    home.mkdir()
    (home / "settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: home)
    for var in ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CONTAINER_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")


@pytest.fixture()
def cloud_container(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_CAP_FLEET_PRESENT", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote")


def test_fleet_machine_enforces_exactly_as_before(fleet_machine) -> None:
    """Property 3. The stand-down must be invisible where the premise holds."""
    assert guard._environment_stands_the_bump_down() is None


def test_cloud_container_stands_the_bump_down(cloud_container) -> None:
    stood = guard._environment_stands_the_bump_down()
    assert stood is not None
    assert stood.value is False
    assert stood.evidence.strip()


def test_stand_down_returns_none_so_the_guard_chain_continues(cloud_container, capsys: pytest.CaptureFixture[str]) -> None:
    """Property 1, REWRITTEN after the first version of it missed a critical.

    The original asserted only that the advisory carried no
    `permissionDecision` — true, and beside the point. `dispatch`'s chain loop
    is `if out is not None: return out`, so ANY non-None envelope claims the
    slot and ends evaluation: the advisory silently skipped every guard
    registered after this one, `validate-commit` included. The deny it replaced
    short-circuited identically, which is why it looked safe — a deny makes the
    skipped guards moot, an allow does not.

    So the property is not "decides nothing"; it is "returns nothing". That is
    what lets the chain continue, and it is the only shape that means stand-down
    rather than override.
    """
    assert guard._stand_down_notice("some message") is None
    assert "some message" in capsys.readouterr().err
    assert not hasattr(guard, "_warn"), (
        "the envelope-returning form must stay deleted, not merely unused — "
        "a caller reaching for it reintroduces the chain short-circuit"
    )


def test_stand_down_writes_a_durable_audit_line(cloud_container, tmp_path: Path) -> None:
    """Property 2. Without this line the downgrade is indistinguishable from
    deleting the guard."""
    git_root = tmp_path / "repo"
    (git_root / ".git").mkdir(parents=True)

    guard._log_environment_stand_down(
        str(git_root), "sess-1", "/somewhere/other-repo", "no fleet on this host"
    )

    logs = list(git_root.rglob("overrides.log"))
    assert logs, "no overrides.log written — the stand-down left no trace"
    body = logs[0].read_text(encoding="utf-8")
    assert "STAND-DOWN-FOREIGN-REPO-WRITE" in body
    assert "sess-1" in body
    assert "other-repo" in body
    assert "no fleet on this host" in body


def test_an_unwritable_audit_log_still_lets_the_write_proceed(cloud_container, capsys: pytest.CaptureFixture[str]) -> None:
    """Fail-open, but LOUDLY: an unrecorded stand-down is a visibility defect
    worth a line on stderr, never a reason to block the operator's write."""
    guard._log_environment_stand_down(
        "/definitely/not/a/real/root", "sess-2", "target", "evidence"
    )
    # No exception. Whether it printed depends on where the failure landed;
    # the contract under test is that it returned rather than raising.


def test_the_override_restores_enforcement(cloud_container, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that DOES carry a fleet but reads as remote must be correctable
    by the operator, or the heuristic becomes the new impossible ask."""
    monkeypatch.setenv("COORDINATOR_CAP_FLEET_PRESENT", "1")
    assert guard._environment_stands_the_bump_down() is None


def test_a_broken_capability_layer_leaves_the_guard_untouched(cloud_container, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail open toward TODAY'S behaviour: if the capability module cannot be
    consulted, the bump enforces exactly as it did before it existed."""
    import builtins

    real_import = builtins.__import__

    def exploding_import(name, *args, **kwargs) -> ModuleType:
        if name == "coordinator_core.environment":
            raise ImportError("boom")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", exploding_import)
    assert guard._environment_stands_the_bump_down() is None


# ---------------------------------------------------------------------------
# END-TO-END, THROUGH `check_bump_foreign_repo_write` ITSELF.
#
# Everything above tests the stand-down PREDICATE and its audit line in
# isolation. That was the whole of this file while the mechanism lived here
# as four private functions; once it moved to the shared
# `_write_bump_stand_down` module, predicate-level coverage stopped proving
# anything about THIS guard -- a rewiring that dropped the call site
# entirely, or consulted it before the marker check, would leave every test
# above green. These three run the real entry point instead, and are the
# same three properties the two ported surfaces now pin for themselves.
# ---------------------------------------------------------------------------


@pytest.fixture()
def exploding_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    """The capability layer itself unhappy. Patched at
    `coordinator_core.environment.capability`, the attribute
    `_write_bump_stand_down` imports inside its own function body, so the
    raise lands where the guard actually consults it."""

    def boom(*args, **kwargs):
        raise RuntimeError("capability layer unavailable")

    monkeypatch.setattr(environment, "capability", boom)


def _foreign_commit_cmd(repos) -> str:
    return "git -C %s commit --allow-empty -m x" % _posix(repos["foreign"])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_guard_stands_down_end_to_end_on_a_host_with_no_fleet(
    repos, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _clean_bump_env
) -> None:
    """The `git commit` into a granted sibling that this guard has allowed on
    a cloud container since 2026-09-05 -- pinned through the entry point, not
    the predicate."""
    _set_anchor(monkeypatch, repos, "sess-c4-sd-cloud")
    monkeypatch.delenv("COORDINATOR_CAP_FLEET_PRESENT", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote")

    result = _enveloped(guard.check_bump_foreign_repo_write)(
        _foreign_commit_cmd(repos), "sess-c4-sd-cloud", str(repos["anchor"]), {}
    )

    assert result is None
    err = capsys.readouterr().err
    assert "STOOD DOWN" in err
    assert "PM assent" not in err
    assert "cross-repo memo" in err
    assert "COORDINATOR_CAP_FLEET_PRESENT=1" in err
    logs = list(repos["anchor"].rglob("overrides.log"))
    assert logs and any(
        "STAND-DOWN-FOREIGN-REPO-WRITE" in p.read_text(encoding="utf-8") for p in logs
    ), "this surface's audit token must survive the move to the shared module"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_guard_still_bumps_end_to_end_where_the_premise_holds(
    repos, monkeypatch: pytest.MonkeyPatch, _clean_bump_env
) -> None:
    """Property 3 of this file's header, through the entry point: on a fleet
    machine the stand-down must be invisible."""
    _set_anchor(monkeypatch, repos, "sess-c4-sd-fleet")

    result = _enveloped(guard.check_bump_foreign_repo_write)(
        _foreign_commit_cmd(repos), "sess-c4-sd-fleet", str(repos["anchor"]), {}
    )

    assert result is not None
    # Advisory-by-ruling (307ea22403 DR-475; b17ec35251): the bump allows with one line.
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert result["hookSpecificOutput"]["additionalContext"].startswith("Advisory: ")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_guard_bumps_end_to_end_when_the_capability_layer_raises(
    repos, monkeypatch: pytest.MonkeyPatch, cloud_container, exploding_capability, _clean_bump_env
) -> None:
    """Fail open toward TODAY'S behaviour: venue markers say "stand down",
    the capability layer cannot answer, the guard denies as it did before the
    mechanism existed."""
    _set_anchor(monkeypatch, repos, "sess-c4-sd-broken-cap")

    result = _enveloped(guard.check_bump_foreign_repo_write)(
        _foreign_commit_cmd(repos), "sess-c4-sd-broken-cap", str(repos["anchor"]), {}
    )

    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert result["hookSpecificOutput"]["additionalContext"].startswith("Advisory: ")
