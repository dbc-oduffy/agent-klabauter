"""Path and write-boundary guards return AlternativeRecords; the subagent render drops overrides."""

from __future__ import annotations

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import (
    block_drive_root_new_dir_bash_write as drive_root,
    block_external_workspace_vcs_write as external,
    block_held_push as held_push,
    block_push_pr_non_owned_remote as push_pr,
    block_whole_filesystem_scan as scan,
)
from coordinator_core.guard_messages.alternative_record import (
    AlternativeRecord,
    Audience,
    Override,
)
from coordinator_core.guard_messages.render import render


def _text(envelope: dict) -> str:
    return envelope["hookSpecificOutput"]["permissionDecisionReason"]


def _has_override(record: AlternativeRecord) -> bool:
    return any(isinstance(m, Override) for m in record.members)


def test_topic_branch_push_hold_carries_no_override():
    record = held_push._deny_record("main", "frozen")
    assert not _has_override(record)
    assert "push-hold clear" in _text(render(record, Audience.EM))


@pytest.mark.parametrize(
    "record",
    [
        external._deny_record("git commit", "p4_x"),
        external._deny_record("git commit", None),
        push_pr._deny_record("git push", "github.com/theirs/repo"),
    ],
)
def test_overrideless_records_render_the_same_for_every_audience(record):
    assert not _has_override(record)
    em = _text(render(record, Audience.EM))
    assert em == _text(render(record, Audience.EM, override_note="NOTE"))
    assert "NOTE" not in em


def test_whole_filesystem_scan_returns_a_record_with_a_scoped_alternative():
    out = scan.check({"tool_name": "Bash", "tool_input": {"command": "find ~ -name x"}, "cwd": None})
    assert isinstance(out, AlternativeRecord) and not _has_override(out)
    assert "whole-filesystem scan" in _text(render(out, Audience.EM))


def test_whole_filesystem_scan_still_allows_a_scoped_search():
    assert scan.check({"tool_name": "Bash", "tool_input": {"command": "find src -name x"}, "cwd": None}) is None


def test_drive_root_denies_at_every_level_as_a_box_degrading_registry_entry(monkeypatch):
    # block-drive-root-new-dir-bash-write is BOX_DEGRADING in deny_registry, so the level never softens it.
    for level in ("strict", "warn", "off"):
        monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", level)
        machine_profile.reset_cache()
        out = drive_root._deny("stray")
        assert isinstance(out, AlternativeRecord) and out.verdict_kind == "deny"
    machine_profile.reset_cache()
