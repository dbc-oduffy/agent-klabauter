"""Tests for the IBMDT item-6 fix in
``coordinator_core.bash_guards.block_subagent_commit``: a subagent's
stdin- or heredoc-fed Python interpreter whose body imports
``coordinator_core.git.commit`` now denies.

Before this fix, ``check()`` ran every matcher against ``cmd_for_scan`` --
``cmd`` with heredoc BODIES already discarded by ``_strip_heredoc_bodies``
(a step that exists for an unrelated false-positive reason: heredoc prose
that merely mentions ``commit`` should not deny). That discard made an
actual ``python3 <<'PYEOF'`` body invisible to every matcher, including
the cheap ``_prefilter_mentions_commit`` pre-filter that gates them all --
confirmed live (this planning session's own probe): a heredoc importing
``commit_paths`` passed the served guard while an equivalent ``python3 -c``
payload was denied.

Pure Python -- no shell spawns, no filesystem writes. Identity resolution
is monkeypatched directly onto the guard module object, the same
seam-patching pattern ``test_block_subagent_commit.py`` uses.

Spec backlink: coordinator_core/bash_guards/block_subagent_commit.py
(part 22, `_has_python_heredoc_or_stdin_git_commit_import`)
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

_SUBAGENT_TYPE = "coordinator:executor"
_GIT_COMMIT_AGENT_TYPE = "coordinator:git-commit-agent"


def _payload(command, agent_id: str = "deadbeef0123", agent_type=None, session_id: str = "sess1"):
    p: Dict[str, Any] = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": session_id,
        "cwd": None,
    }
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    return p


def _subagent(monkeypatch, subagent_type=_SUBAGENT_TYPE) -> None:
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(
        guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    monkeypatch.setattr(
        guard,
        "_read_backpointer_subagent_type",
        lambda git_root, agent_id: subagent_type,
    )


def _denies(monkeypatch, cmd):
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is not None, f"expected DENY for: {cmd!r}"
    assert (
        result["hookSpecificOutput"]["permissionDecision"] == "deny"
    ), f"expected DENY for: {cmd!r}"
    return result


def _allows(monkeypatch, cmd, agent_type=_SUBAGENT_TYPE) -> None:
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=agent_type))
    assert result is None, f"expected ALLOW for: {cmd!r}, got {result!r}"


# ---------------------------------------------------------------------------
# The confirmed bypass, and its fix
# ---------------------------------------------------------------------------


_MEMO_HEREDOC = (
    "python3 - <<'PYEOF'\n"
    "from coordinator_core.git.commit import commit_paths\n"
    "commit_paths('sess1', ['a.py'], message='msg')\n"
    "PYEOF"
)


def test_memo_shape_heredoc_import_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memo's exact shape -- a stdin-fed (``python3 -``) heredoc
    whose body imports ``commit_paths`` from ``coordinator_core.git.
    commit`` -- previously passed the served guard. It must now deny.
    """
    _denies(monkeypatch, _MEMO_HEREDOC)


def test_same_heredoc_without_import_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same heredoc shape, body swapped for text with no import and
    no other commit-shaped signal, must still allow -- the fix is scoped
    to the import, not to every ``python3 <<EOF`` heredoc.
    """
    cmd = (
        "python3 - <<'PYEOF'\n"
        "print('hello world')\n"
        "PYEOF"
    )
    _allows(monkeypatch, cmd)


def test_bare_python_heredoc_without_stdin_dash_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``python3 <<'PYEOF'`` (no leading ``-`` argv, heredoc feeds stdin
    implicitly) with the same import body.
    """
    cmd = (
        "python3 <<'PYEOF'\n"
        "from coordinator_core.git.commit import commit_paths\n"
        "commit_paths('sess1', ['a.py'])\n"
        "PYEOF"
    )
    _denies(monkeypatch, cmd)


def test_import_statement_form_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``import coordinator_core.git.commit`` (module import, not a
    ``from ... import`` name) is also a matched shape.
    """
    cmd = (
        "python3 - <<'PYEOF'\n"
        "import coordinator_core.git.commit as gc\n"
        "gc.commit_paths('sess1', ['a.py'])\n"
        "PYEOF"
    )
    _denies(monkeypatch, cmd)


def test_from_git_import_commit_form_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``from coordinator_core.git import commit`` (submodule import via
    the package, third recognized spelling).
    """
    cmd = (
        "python3 - <<'PYEOF'\n"
        "from coordinator_core.git import commit\n"
        "commit.commit_paths('sess1', ['a.py'])\n"
        "PYEOF"
    )
    _denies(monkeypatch, cmd)


def test_piped_stdin_python_c_script_literal_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """No heredoc at all -- the script text is a quoted literal piped
    into ``python3`` via stdin (``echo '<script>' | python3``).
    """
    cmd = (
        "echo 'from coordinator_core.git.commit import commit_paths; "
        "commit_paths(\"sess1\", [\"a.py\"])' | python3"
    )
    _denies(monkeypatch, cmd)


def test_piped_stdin_without_import_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = "echo 'print(1)' | python3"
    _allows(monkeypatch, cmd)


def test_heredoc_piped_into_python_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Heredoc attached to ``cat``, piped into ``python3`` on the same
    line -- the interpreter is not the token immediately before ``<<``.
    """
    cmd = (
        "cat <<'PYEOF' | python3\n"
        "from coordinator_core.git.commit import commit_paths\n"
        "commit_paths('sess1', ['a.py'])\n"
        "PYEOF"
    )
    _denies(monkeypatch, cmd)


def test_heredoc_fed_to_non_python_interpreter_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heredoc that mentions the module path but is fed to ``bash``,
    not a Python interpreter, is out of this matcher's scope (it may
    still be caught by unrelated matchers, but this shape carries no
    other commit-shaped signal either).
    """
    cmd = (
        "bash - <<'SHEOF'\n"
        "echo coordinator_core.git.commit\n"
        "SHEOF"
    )
    _allows(monkeypatch, cmd)


# ---------------------------------------------------------------------------
# Import-only allows; call/reference/dynamic denies
# ---------------------------------------------------------------------------


def _heredoc(body):
    return "python3 - <<'PYEOF'\n" + body + "\nPYEOF"


@pytest.mark.parametrize(
    "body",
    [
        "import coordinator_core.git.commit\nprint(coordinator_core.git.commit.__file__)",
        "import coordinator_core.git.commit as gc\nprint(gc.__name__)",
        "from coordinator_core.git import commit\nprint(commit.__doc__)",
        "from coordinator_core.git import commit as c\nprint(dir(c))",
        "from coordinator_core.git.commit import CommitRefused\nprint(CommitRefused)",
        "from coordinator_core.git.commit import (\n    CommitRefused,\n)\nprint(CommitRefused)",
    ],
)
def test_import_only_heredoc_allows(monkeypatch: pytest.MonkeyPatch, body) -> None:
    _allows(monkeypatch, _heredoc(body))


@pytest.mark.parametrize(
    "body",
    [
        "import coordinator_core.git.commit\ncoordinator_core.git.commit.commit_paths('s', ['a'])",
        "import coordinator_core.git.commit as gc\ngc.stage_paths_in_process('r', ['a'])",
        "from coordinator_core.git import commit as c\nc.commit_paths('s', ['a'])",
        "from coordinator_core.git.commit import stage_paths_in_process\nstage_paths_in_process('r', ['a'])",
        "from coordinator_core.git.commit import commit_paths as cp\ncp('s', ['a'])",
        "from coordinator_core.git.commit import (\n    commit_paths,\n)\nf = commit_paths\nf('s', ['a'])",
        "from coordinator_core.git.commit import *\ncommit_paths('s', ['a'])",
        "import coordinator_core.git.commit as gc\ngetattr(gc, 'comm' + 'it_paths')('s', ['a'])",
        "import coordinator_core.git.commit as gc\ngc.__getattribute__('comm' + 'it_paths')('s', ['a'])",
        "import importlib\nm = importlib.import_module('coordinator_core.git.commit')\nm.x()\n"
        "import coordinator_core.git.commit",
    ],
)
def test_import_and_call_heredoc_denies(monkeypatch: pytest.MonkeyPatch, body) -> None:
    _denies(monkeypatch, _heredoc(body))


def test_script_file_import_only_allows_and_call_denies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    only = tmp_path / "only.py"
    only.write_text("from coordinator_core.git import commit\nprint(commit.__file__)\n")
    calls = tmp_path / "calls.py"
    calls.write_text(
        "from coordinator_core.git.commit import commit_paths\ncommit_paths('s', ['a'])\n"
    )
    only_arg = only.as_posix()
    calls_arg = calls.as_posix()
    _allows(monkeypatch, f"python3 {only_arg}")
    _denies(monkeypatch, f"python3 {calls_arg}")


# Public commit.py functions that are not commit acts: a pure formatter,
# byte-counter telemetry, the push-due marker and a reader of the bytes git would store. Any new public function stays
# out of this set until someone classifies it, so it fails the ratchet below
# until it is either added to _GIT_COMMIT_ENTRY_POINTS or deliberately named here.
_NON_COMMIT_PUBLIC = frozenset(
    {
        "sync_report", "bind_byte_counter", "reset_byte_counter", "bytes_read_total",
        "write_due_marker", "mark_cold_commit", "autocrlf_checkin_bytes",
    }
)


def test_entry_point_set_matches_commit_module_public_functions() -> None:
    import inspect

    from coordinator_core.git import commit as mod

    public = {
        n
        for n, f in inspect.getmembers(mod, inspect.isfunction)
        if not n.startswith("_") and f.__module__ == mod.__name__
    }
    assert public - _NON_COMMIT_PUBLIC == set(guard._GIT_COMMIT_ENTRY_POINTS)


# ---------------------------------------------------------------------------
# Regression: the sanctioned route still allows
# ---------------------------------------------------------------------------


def test_ceremony_commit_v2_op_door_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``ceremony.commit_v2`` through the op door, for the one identity
    permitted to use it, must still allow -- this fix's new matcher never
    fires on it (no heredoc, no stdin-piped python, no import), and must
    not regress the existing ownership-gated allow path.
    """
    _subagent(monkeypatch, subagent_type=_GIT_COMMIT_AGENT_TYPE)
    monkeypatch.setattr(
        guard,
        "_git_commit_agent_may_commit",
        lambda cmd_for_scan, git_root, session_id, cwd: (True, ""),
    )
    cmd = (
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        "'{\"worktree_root\": \"/repo\", \"paths\": [\"src/foo.py\"], \"message\": \"x\"}'"
    )
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_GIT_COMMIT_AGENT_TYPE))
    assert result is None, f"expected ALLOW for: {cmd!r}, got {result!r}"


def test_ordinary_python_dash_m_pytest_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain, common dispatched-agent command -- must not regress."""
    _allows(monkeypatch, "python3 -m pytest coordinator_core/tests/test_x.py")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
