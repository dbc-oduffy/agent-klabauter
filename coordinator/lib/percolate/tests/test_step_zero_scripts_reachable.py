"""C8 (docs/plans/2026-09-01-the-dogfooded-install-stops-lying-about.md) --
`chain-walk.py`, `normalize-env.py`, `install-maximalist.py` (all three live
under `coordinator/scripts/`) are authoring-only: verified against
`setup/publish-targets.portable`'s real target/allowlist resolution, never
against source-file existence or reachability alone.

Ledger item 1 (F-008). The decision (recorded in this chunk's dispatch brief,
`state/dispatch-briefs/2026-09-01-the-dogfooded-install-stops-lying-about/C8.md`)
is DECIDED authoring-only -- these three scripts are not published, and
nothing published may name them as reachable either. This test is the
closure evidence: the PROJECTION (what `setup/publish-targets.portable`'s
rows actually resolve into), not the commit that landed the scripts or a
grep of DoE's INSTALL.md prose.

Mechanism (uses `coordinator.lib.percolate.targets.parse_portable_rows`, the
same shared parser `test_post_transform_projection_parses.py` calls --
Rather than each test module keeping its
own field-indexed copy):

  1. Parse every row of `setup/publish-targets.portable` into
     `(name, source_subdir, allowlist)`.
  2. Assert no row's `source_subdir` is `coordinator/scripts` (or any path
     that would resolve TO it) -- i.e. no row roots a publish at the
     directory these three scripts live in.
  3. Assert no row's allowlist names any of the three scripts by basename
     (a row could in principle allowlist a `coordinator/scripts/<file>`-relative
     entry from an unrelated `source_subdir` via `source_map`; scanning every
     row's allowlist, not just rows rooted at `coordinator/scripts`, closes
     that gap too).
  4. Pin the one row that DOES publish `scripts/setup.py`'s own directory
     (`agent-klabauter-scripts`, source_subdir `scripts` -- this repo's
     TOP-LEVEL `scripts/`, a different directory from `coordinator/scripts/`)
     to its known-correct, three-entry allowlist (`setup.py,setup.cmd,test_setup.py`)
     -- catching the exact half-named-path bug this ledger item describes if
     anyone ever widens that allowlist to include the three coordinator/scripts
     entries by mistake.

Negative-spec: does NOT reach into coordinator-content-repo's mirror or source tree (that
half of item 1 -- confirming DoE's C6 strip actually landed in the published
`commands/install.md` -- is DoE's own closure evidence, sequenced explicitly
AFTER their percolate round per this chunk's dispatch brief; this test's
scope is agent-klabauter's own publish-surface row set only). Does NOT assert file
existence/non-existence of the three scripts on disk -- their presence
under `coordinator/scripts/` is not in question; whether the publish
topology reaches them is.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator.lib.percolate.targets import parse_portable_rows as _parse_portable_rows

pytestmark = [pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PORTABLE_TARGETS_PATH = _REPO_ROOT / "setup" / "publish-targets.portable"

_STEP_ZERO_SCRIPTS = ("chain-walk.py", "install-maximalist.py")

_NORMALIZE_ENV_SPELLINGS = {"normalize-env.py", "normalize-env.cmd", "normalize-env.ps1"}

_UNPUBLISHED_SOURCE_SUBDIR = "coordinator/scripts"
_NORMALIZE_ENV_ROW = "agent-klabauter-coordinator-scripts"


def test_portable_targets_file_exists():
    assert _PORTABLE_TARGETS_PATH.is_file(), (
        f"{_PORTABLE_TARGETS_PATH} not found -- cannot evaluate the publish-surface "
        "projection this test is the closure evidence for."
    )


def test_only_the_normalize_env_row_is_rooted_at_coordinator_scripts():
    rows = _parse_portable_rows(_PORTABLE_TARGETS_PATH)
    offending = [
        row["name"]
        for row in rows
        if (
            row["source_subdir"] == _UNPUBLISHED_SOURCE_SUBDIR
            or row["source_subdir"].startswith(_UNPUBLISHED_SOURCE_SUBDIR + "/")
        )
        and row["name"] != _NORMALIZE_ENV_ROW
    ]
    assert not offending, (
        f"row(s) {offending} root a publish at {_UNPUBLISHED_SOURCE_SUBDIR} -- "
        "only the normalize-env row may; chain-walk.py/install-maximalist.py stay "
        "authoring-only (C8)."
    )


def test_normalize_env_row_publishes_exactly_its_three_spellings():
    rows = [row for row in _parse_portable_rows(_PORTABLE_TARGETS_PATH) if row["name"] == _NORMALIZE_ENV_ROW]
    assert len(rows) == 1, f"expected exactly one {_NORMALIZE_ENV_ROW} row, found {len(rows)}"
    row = rows[0]
    assert row["source_subdir"] == _UNPUBLISHED_SOURCE_SUBDIR
    entries = {entry.strip() for entry in row["allowlist"].split(",") if entry.strip()}
    assert entries == _NORMALIZE_ENV_SPELLINGS


def test_no_row_allowlists_a_step_zero_script_by_basename():
    rows = _parse_portable_rows(_PORTABLE_TARGETS_PATH)
    for script in _STEP_ZERO_SCRIPTS:
        offending = [
            row["name"]
            for row in rows
            if script in {entry.strip() for entry in row["allowlist"].split(",") if entry.strip()}
        ]
        assert not offending, (
            f"{script} is allowlisted by row(s) {offending} -- resolved INTO a named "
            "mirror, contradicting the C8 authoring-only decision."
        )


def test_top_level_scripts_row_allowlist_never_names_a_step_zero_script():
    """`agent-klabauter-scripts` (source_subdir `scripts` -- this repo's
    TOP-LEVEL scripts/, scripts/setup.py's own directory, a different tree
    from coordinator/scripts/) keeps the setup entrypoints and never names a
    Step Zero script: that widening is the exact half-named-path bug this
    ledger item describes -- catch it here rather than downstream in a mirror
    diff. Other installer entrypoints may join the row; an exact-set pin
    turned every one of them into a false red."""
    rows = _parse_portable_rows(_PORTABLE_TARGETS_PATH)
    scripts_rows = [row for row in rows if row["name"] == "agent-klabauter-scripts"]
    assert len(scripts_rows) == 1, (
        "expected exactly one agent-klabauter-scripts row in "
        f"{_PORTABLE_TARGETS_PATH}, found {len(scripts_rows)}"
    )
    row = scripts_rows[0]
    assert row["source_subdir"] == "scripts"
    allowlist_entries = {entry.strip() for entry in row["allowlist"].split(",") if entry.strip()}
    assert {"setup.py", "setup.cmd", "test_setup.py"} <= allowlist_entries
    for script in _STEP_ZERO_SCRIPTS:
        assert script not in allowlist_entries
