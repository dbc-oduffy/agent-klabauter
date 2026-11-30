"""apply --help states the --decisions-file JSON schema; no process spawn."""

from __future__ import annotations

import pytest

from coordinator_core.consolidate_assemble.apply import main_apply


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_states_decisions_schema(flag, capsys):
    assert main_apply([flag]) == 0
    out = capsys.readouterr().out
    assert '{"disposition": "<value>"}' in out
    assert '{"value": "<value>"}' in out
    for family in (
        "j-delete-<branch>",
        "j-absorb-<branch>",
        "j-worktree-dirty-<path>",
        "j-behind-main",
        "j-merge-ready",
    ):
        assert family in out
    for value in ("keep", "superseded", "preserve", "proceed-anyway", "stop-here"):
        assert value in out


def test_usage_path_also_renders_without_format_error(capsys):
    assert main_apply(["--session-id"]) != 0
    assert '{"disposition": "<value>"}' in capsys.readouterr().err
