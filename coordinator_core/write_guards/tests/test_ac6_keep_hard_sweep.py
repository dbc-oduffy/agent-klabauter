"""Historical diff checks and registration classes for the surviving guards."""
from __future__ import annotations

import functools
import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch as bash_dispatch
from coordinator_core.bash_guards.dispatch import AdvisoryValue, GuardBand
from coordinator_core.write_guards import engine as write_engine
from coordinator_core.win_portability import (
    no_console_creationflags,
    no_console_passthrough_kwargs,
)

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BASELINE = "6277a0550"

# AC6 asks "did the CENSUS touch a keep-hard guard?", not "did anyone touch
# it on this shared branch?". A plain _BASELINE..HEAD range sweep catches
# every commit landed by every concurrent session sharing this tree over
# that window -- including unrelated plans' chunks -- and goes red on any of
# them touching a keep-hard module's path for reasons that have nothing to
# do with the census. (Observed: 50fb58816, "C9b: import diet on nine
# write_guards modules", a pure import-deferral from the UNRELATED
# 2026-08-06-windows-hot-path-less-work-per-interpreter.md plan, touched
# guard_doctrine_surface_edits.py and made a naive range sweep fail here.)
#
# So: identify the census's OWN commits by their recorded `disposition_ref`
# shas on this plan's spine (docs/plans/2026-08-06-apply-guard-class-census.md,
# `- id: C<n>` entries), not by a subject-line pattern or a raw range. Diff
# each keep-hard module against ONLY that fixed commit set. A future reader
# tempted to simplify this back to a plain range sweep: don't -- that
# reintroduces false reds from any other session's concurrent, unrelated
# commits on this same branch.
_CENSUS_COMMITS = (
    "f3ca180e6",
    "679ea50f0",
    "18d5a571c",
    "768bc8a52",
    "a69586381",
    "c52e9c58f",
    "cea9e5cde",
    "02d9057c5",
    "018f8b371",
    "30caac162",
    "042571418",
    "d1113d2b8",
    "b4a375273",
    "b27e894a5",
    "ef26a3998",
    "4fc6f1cb7",
    "a3eefd105",
    "71065167f",
)

# --- write_guards: byte-identity is NOT the bar; CLASS/PRIORITY pinned ----
_WRITE_KEEP_HARD = {
    "block_disarm_marker_sentinel_write.py": ("hard-deny", 130),
    "guard_settings_json_write.py": ("hard-deny", 131),
    "block_worktree_sentinel_write.py": ("hard-deny", 129),
}

# --- bash_guards: (band, fail_closed, advisory_value); NO_CONTENT_DIFF for
# every entry except the two named message-text exceptions, and the
# EM-ruled destructive-action module (class-stability only, diff allowed).
_BASH_KEEP_HARD_NO_DIFF = {
    "block_subagent_commit.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
    "block_stash_destruction.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
    "block_approval_sentinel_creation.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
    "block_worktree_sentinel_creation.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
    "block_reviewer_bash_outside_allowlist.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
    "check_test_suite_invocation.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
}

_BASH_KEEP_HARD_CLASS_STABLE_ONLY = {
    "block_subagent_destructive_action.py": (GuardBand.CONFINEMENT_DENY, True, AdvisoryValue.NOT_COST_ARGUED),
}

_ENTRY_NAME_BY_MODULE = {
    "block_subagent_commit.py": "block-subagent-commit",
    "block_stash_destruction.py": "block-stash-destruction",
    "block_approval_sentinel_creation.py": "block-approval-sentinel-creation",
    "block_worktree_sentinel_creation.py": "block-worktree-sentinel-creation",
    "block_reviewer_bash_outside_allowlist.py": "block-reviewer-bash-outside-allowlist",
    "check_test_suite_invocation.py": "check-test-suite-invocation",
    "block_subagent_destructive_action.py": "block-subagent-destructive-action",
}


@functools.lru_cache()
def _has_baseline() -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", _BASELINE],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        **no_console_creationflags(),
    )
    if result.returncode != 0:
        return False
    for sha in _CENSUS_COMMITS:
        result = subprocess.run(
            ["git", "cat-file", "-e", sha],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            **no_console_creationflags(),
        )
        if result.returncode != 0:
            return False
    return True


@pytest.fixture(autouse=True)
def _require_baseline():
    if not _has_baseline():
        pytest.skip(
            "plan baseline commit %s (or a recorded census disposition_ref) not "
            "present in this clone's history" % _BASELINE
        )


def _diff_is_empty(rel_path: str) -> bool:
    """True iff NONE of the census's own commits touched rel_path.

    Scoped to _CENSUS_COMMITS, not a _BASELINE..HEAD range -- see the module
    comment above _CENSUS_COMMITS for why a range sweep is wrong here.
    """
    for sha in _CENSUS_COMMITS:
        result = subprocess.run(
            ["git", "diff", "--quiet", "%s^..%s" % (sha, sha), "--", rel_path],
            cwd=str(_REPO_ROOT),
            **no_console_passthrough_kwargs(),
        )
        if result.returncode != 0:
            return False
    return True


@pytest.mark.parametrize("filename,expected", sorted(_WRITE_KEEP_HARD.items()))
def test_write_keep_hard_no_diff_and_class_stable(filename, expected):
    rel_path = "coordinator_core/write_guards/%s" % filename
    assert _diff_is_empty(rel_path), (
        "keep-hard write guard %r has a diff over the plan's range -- "
        "expected NO CHANGE AT ALL (not on the message-string-only "
        "exception list)" % filename
    )
    mod_name = filename[:-3]
    guards, _import_failed = write_engine._discover_guards()
    matches = [g for g in guards if g.name == mod_name]
    assert len(matches) == 1, "expected exactly one registered guard named %r" % mod_name
    g = matches[0]
    expected_cls, expected_priority = expected
    assert g.cls == expected_cls
    assert g.priority == expected_priority


@pytest.mark.parametrize("filename,expected", sorted(_BASH_KEEP_HARD_NO_DIFF.items()))
def test_bash_keep_hard_no_diff_and_class_stable(filename, expected):
    rel_path = "coordinator_core/bash_guards/%s" % filename
    assert _diff_is_empty(rel_path), (
        "keep-hard bash guard %r has a diff over the plan's range -- "
        "expected NO CHANGE AT ALL (not on the message-string-only "
        "exception list)" % filename
    )
    _assert_bash_registration_matches(filename, expected)


@pytest.mark.parametrize("filename,expected", sorted(_BASH_KEEP_HARD_CLASS_STABLE_ONLY.items()))
def test_bash_keep_hard_class_stable_message_edit_allowed(filename, expected):
    """Diff over the plan's range is EXPECTED and PERMITTED for these three
    (message-string-only for the two Windows guards; a real reshape for
    block_subagent_destructive_action.py, per the EM ruling above) -- only
    CLASS/band/fail_closed/advisory_value stability is asserted."""
    _assert_bash_registration_matches(filename, expected)


def _assert_bash_registration_matches(filename, expected):
    expected_band, expected_fail_closed, expected_advisory_value = expected
    entry_name = _ENTRY_NAME_BY_MODULE[filename]
    chain = bash_dispatch._build_guard_chain(
        cmd="echo ac6-keep-hard-sweep-probe",
        session_id="ac6-keep-hard-sweep-probe",
        cwd="/tmp",
        payload={"tool_name": "Bash", "tool_input": {"command": "echo x"}},
        policy_file=None,
        host_is_windows=None,
    )
    matches = [e for e in chain if e.name == entry_name]
    assert len(matches) == 1, "expected exactly one registered chain entry named %r" % entry_name
    entry = matches[0]
    assert entry.band is expected_band
    assert entry.fail_closed is expected_fail_closed
    assert entry.advisory_value is expected_advisory_value
