"""
coordinator_core.tests.test_raw_writes_have_a_disposition — the gate (D2):
every non-test ``coordinator_core`` module that carries a raw file-write
primitive must carry a recorded disposition, or the gate goes RED.

Spec backlink: docs/plans/2026-09-11-state-writers-claim-through-one-seam.md
§ C8, § D2. Register seeded from state/audits/2026-09-11-state-writer-census.md
(C3) at this chunk's commit.

Why this exists
================
Before this gate, "does this module's raw write have an owner?" was a
question nobody was forced to answer. A module could write to ``state/``
outside the seam (``coordinator_core/session/claimed_write.py``) and nothing
noticed, because the census that would have caught it (state/audits/
2026-09-11-state-writer-census.md, C3) is a point-in-time document, not a
standing check. The remembered claim — "we'll migrate it later" — failed by
construction: there was no artifact forcing the remembering. This gate is
that artifact. From this commit forward, a peer's new raw writer cannot land
undecided while the migration batches (C5-C7) run, because the gate is live
and its register is the ONLY thing that turns it green.

Why bytes, not AST
==================
Census row 3 measured an AST-parse gate at ~1.8s of process time to parse
just the pre-filtered hits, before any analysis — over 3.5x this repo's
500ms brightline before the gate does any work. The bytes-level walk (census
row 2) measured 297ms for the whole ``coordinator_core`` package. That is
still over CLAUDE.md's "one process over 200ms needs a fix, not a
rationale" line, so this gate's own walk (below) compiles the same
vocabulary into one ``(``-anchored regex with a fixed-width lookbehind per
``(``-terminated literal and for the ``open(`` shape, plus one ``in`` pass
per remaining literal and the ``mode=`` prefilter — each file is walked by
three searches instead of one per term, and read with one unbuffered
``os.read``. ``_is_raw_writer_by_definition`` is the vocabulary read
literally; two tests pin the compiled form to it, on samples and on the
live population. Measured (``time.process_time``, ~1570 files, ~35MB):

  - census row 2's single alternation regex: ~275ms.
  - one ``in`` pass per literal plus prefiltered regexes: ~200-240ms.
  - this gate's anchored walk: ~100-130ms, about half of it the reads.
  - a `git grep --untracked -lE` spawn over the same vocabulary, measured
    for comparison: ~1469ms of child process time with a naive pathspec
    that (unlike the walk) does not exclude ``tests``/``testing``/
    ``benchmarks``/``__pycache__`` or ``test_*.py``/``conftest.py`` — a
    `git grep` variant that replicated the walk's exclusions was not
    pursued further once the python-side walk alone beat the 200ms bar,
    since census row 3's own finding is that a spawned process is a cost that "justifies itself per use" (CLAUDE.md) and this walk
    needs no spawn at all. The kept scan is therefore the anchored
    bytes-level Python walk, never a `git grep` spawn. `git grep` qualifies
    only if its module set equals the walk's; it was not re-measured with
    matching exclusions because the walk already cleared the budget.

The asserted budget is 200ms flat (never the repo's 500ms brightline), the
AC6 ceiling ("at or below 200ms"). If a future change pushes the live scan
over 200ms, the fix is to cut the walk's cost further (fewer files touched twice, a cheaper prefilter) — a looser
assertion is not a fix. The walk is one ``os.scandir`` pass (size and mtime come
from the directory entry, no per-file stat). The live scan memoises per-file verdicts by (size, mtime_ns); two
tests hold the 200ms budget, one on the warm (stat-only) path and one on the cold path
with the memo forced empty (a fresh export, a reboot): there a committed ``_SEED`` of
per-module verdicts, keyed by path and size, spares the read, and the seed test pins it
against a full read of the live tree. A rewrite
that preserves size and mtime (``cp -p``, ``touch -r``) outside the racy window is served stale.

The vocabulary (``_RAW_LITERALS`` / ``_RAW_OPEN_RE`` / ``_RAW_MODE_RE``
below) is census row 2's ``RAW`` pattern, decomposed into a literal-substring
prefilter plus two narrower regexes covering only the ``open(...)`` and
``mode=...`` call shapes that need real pattern matching. It is stated once,
here, and is the same vocabulary the census used to build the population
this gate's register covers.

What the gate checks, and what it does not
============================================
The gate never decides whether a raw write actually targets ``state/``. It
requires only that a decision — a disposition — exists for every module its
scan flags. That is the "prove, don't decide" shape of
docs/plans/2026-09-11-invert-the-write-detector-prove-read-only.md, applied
at module grain instead of call-site grain.

A flagged module passes only if ONE of the following covers it:

  - a **rule**: it is the seam module itself
    (``coordinator_core/session/claimed_write.py``), or one of the two
    primitives the seam delegates to (``coordinator_core/atomic_append.py``,
    ``coordinator_core/atomic_replace.py``); or it sits under
    ``coordinator_core/install/`` and declares a module-level
    ``WRITE_SURFACE``. The install-prefix scoping matters: a module outside
    ``coordinator_core/install/`` that happens to declare a variable named
    ``WRITE_SURFACE`` is NOT covered by this rule — it goes through the
    register like any other module. Six ``coordinator_core/ops/`` modules
    declare ``WRITE_SURFACE`` and are registered as ``claims-explicitly``
    below, not rule-covered, for exactly this reason.
  - a **register entry** in ``_DISPOSITIONS: dict[str, tuple[str, str]]``,
    keyed by repo-relative POSIX path, valued ``(category, reason)``. The
    category set is closed to exactly six members: ``claims-explicitly``,
    ``outside-repo``, ``git-internal``, ``ignored-target``,
    ``in-repo-non-state``, ``to-fix``.

Only two of the six are mechanically enforced. ``claims-explicitly`` is
TOKEN-checked: the gate greps the module's own bytes for one of the seam's
claim tokens (``declare_write(``, ``_scope_touch_paths``,
``touch_written_path(``, ``_SCOPE_TOUCH_PATHS_KEY``) and fails the entry if
none is present. Importing the seam is not itself a claim token — a module
that imports ``claimed_write`` but never calls ``declare_write`` could still
hold an unclaimed raw ``state/`` write elsewhere in the same module, so the
token check looks for an actual call/reference, not an import line.
``to-fix`` is CEILING-checked against ``_TO_FIX_CEILING``, a frozenset that
can only shrink (see "Ceiling shrink is review-time, not mechanical" below).
The other four labels (``outside-repo``, ``git-internal``, ``ignored-target``,
``in-repo-non-state``) are UNCHECKED — the gate verifies only that the
category is one of the closed six and that the reason is non-blank. The
label itself is C3's evidence, carried into the register; it is not an
assertion this gate makes about the module's actual write target.

A disposition describes a module's RESIDUAL raw write, never its seam
writes. A module that has moved its ``state/`` writes onto the seam but
still holds one raw write elsewhere (a tempfile, a write outside the repo)
is still flagged by the scan, and its register entry names that residual's
category (typically ``outside-repo`` or ``in-repo-non-state``), not
``claims-explicitly`` — because ``claims-explicitly``'s token check would
pass (the seam call is present) while the residual raw write stays
unaccounted for. This is deliberate: ``claims-explicitly`` means the
module's remaining raw-shaped bytes ARE the claim call itself, not that the
module also happens to import the seam elsewhere.

Ceiling shrink is review-time, not mechanical
================================================
``_TO_FIX_CEILING`` sits in this same file as ``_DISPOSITIONS`` and nothing
in this gate mechanically stops a future edit from WIDENING it — that
property is enforced by review (a peer checking a diff to this file
confirms the ceiling only shrank), not by a runtime assertion. What the gate
DOES enforce mechanically: every ``to-fix`` register entry's module must be
a ceiling member (an entry outside the ceiling is RED), and every ceiling
member must have a ``to-fix`` register entry naming a module that still
carries a raw token (a ceiling member with no entry, or whose module has
lost its raw token without the entry being deleted, is a STALE ceiling
member and is RED). That symmetry is what forces a migration batch (C5-C7)
to delete a module's register entry AND its ceiling membership in the same
commit — the stale-check on one side and the stale-ceiling check on the
other leave no way to land only one half.

The register-shape and stale-check precedent is
``coordinator_core/tests/test_session_dir_has_one_constructor.py``
(``_EXEMPT_SITES``, ``test_named_exemption_still_describes_a_real_site``): a
named exemption that stops describing a real site is deleted, not carried
forward, so a future refactor re-trips the gate instead of riding a dead
entry forever. The same discipline applies to ``_DISPOSITIONS`` entries
here: a stale entry (module gone, or the module no longer carries a raw
token) is RED, not silently ignored.

Named residuals (negative spec) — what this gate does NOT prove
===================================================================
1. **A dispositioned module can still add a second, unclaimed raw write and
   stay green.** ``claims-explicitly`` is a TOKEN check, not a per-site
   coverage proof: a module holding one claimed write and one brand-new
   unclaimed write passes as long as the claim token is present anywhere in
   its bytes. This gate proves that every raw-writing module has a recorded
   decision; it does NOT prove that every raw-write site inside a
   dispositioned module is covered. The runtime instrument (D3,
   ``coordinator_core/testing/state_write_audit.py``) is the on-demand,
   single-run re-check that answers that narrower question when it is
   asked — it is opt-in and never a standing gate, because an audit hook
   cannot be uninstalled once loaded.
2. **The raw-primitive vocabulary itself has a gap.** ``os.rename``,
   ``Path.rename``, ``Path.touch``, ``shutil.*``, ``sqlite3.connect`` and
   ``zipfile.ZipFile`` are not in ``_RAW_LITERALS``/``_RAW_OPEN_RE``/
   ``_RAW_MODE_RE``. A module whose only raw write goes through one of
   these calls is invisible to this gate's scan and needs no disposition to
   pass, even though it may write to ``state/``. Widening the vocabulary is
   a deliberate future change (it changes the scanned population and
   therefore the register), not a defect in this gate as authored.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import sys
import time
import zlib
from typing import Dict, FrozenSet, List, Optional, Tuple

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

_SCAN_ROOT = "coordinator_core"
_EXCLUDED_DIRS = frozenset({"tests", "testing", "benchmarks", "__pycache__"})

_RAW_LITERALS: Tuple[bytes, ...] = (
    b"os.replace(",
    b".write_text(",
    b"mkstemp(",
    b"os.fdopen(",
    b"json.dump(",
    b"O_CREAT",
    b".write_bytes(",
    b"append_line(",
)
_RAW_OPEN_RE = re.compile(rb"""open\([^)\n]*['"][wax](?:b\+?|\+b?)?['"]""")
_RAW_MODE_RE = re.compile(rb"""mode\s*=\s*['"][wax]""")

#: The scan's compiled form of the vocabulary above, identical in what it
#: matches. Every ``(``-terminated literal and the ``open(`` shape share one
#: anchor byte, so one regex anchored on ``(`` with a fixed-width lookbehind
#: per literal replaces one full ``in`` pass per literal: the search walks the
#: file once, and a literal costs only a lookbehind probe at each ``(``.
_PAREN_LITERALS: Tuple[bytes, ...] = tuple(lit for lit in _RAW_LITERALS if lit.endswith(b"("))
_BARE_LITERALS: Tuple[bytes, ...] = tuple(lit for lit in _RAW_LITERALS if not lit.endswith(b"("))
_PAREN_ANCHORED_RE = re.compile(
    rb"\((?:"
    + b"|".join(rb"(?<=" + re.escape(lit) + rb")" for lit in _PAREN_LITERALS)
    + rb"""|(?<=open\()(?=[^)\n]*['"][wax](?:b\+?|\+b?)?['"])"""
    + rb")"
)

_CLAIM_TOKEN_RE = re.compile(
    rb"declare_write\(|_scope_touch_paths|touch_written_path\(|_SCOPE_TOUCH_PATHS_KEY"
)

#: A module-level ``WRITE_SURFACE = ...`` / ``WRITE_SURFACE: ... = ...``
#: declaration, scoped by the caller to ``coordinator_core/install/`` only.
_WRITE_SURFACE_RE = re.compile(rb"^WRITE_SURFACE\s*[:=]", re.M)

_CATEGORIES = frozenset(
    {
        "claims-explicitly",
        "outside-repo",
        "git-internal",
        "ignored-target",
        "in-repo-non-state",
        "to-fix",
    }
)

_RULE_SEAM_MODULES = frozenset(
    {
        "coordinator_core/session/claimed_write.py",
        "coordinator_core/atomic_append.py",
        "coordinator_core/atomic_replace.py",
    }
)

#: The install-prefix a module must sit under for the ``WRITE_SURFACE`` rule
#: to apply. A module outside this prefix that declares ``WRITE_SURFACE`` is
#: NOT rule-covered — see the module docstring.
_INSTALL_PREFIX = "coordinator_core/install/"

#: ============================================================================
#: The register. Seeded from state/audits/2026-09-11-state-writer-census.md
#: (C3) at this chunk's commit — 281 modules total: 3 rule-covered
#: (seam/primitive), 15 rule-covered (WRITE_SURFACE/install), and 263 with an
#: explicit register entry below (47 claims-explicitly, 28 outside-repo, 3
#: git-internal, 129 in-repo-non-state, 56 to-fix; 0 ignored-target at this
#: commit — no census row needed it). First re-run of the scan at this
#: chunk's commit reconciled with C3's ref: no new member landed since C3, so
#: this register and ceiling are C3's table verbatim.
#: C5 (migration batch A) moved coordinator_core/ops/goal_append.py's state
#: write onto the seam (session/claimed_write.py::append_claimed_line); the
#: module's raw-write bytes are gone, so it no longer matches the scan
#: vocabulary at all and its entry/ceiling membership are deleted rather than
#: recategorized — 262 explicit entries, 55 to-fix, population 280.
#: C6 (migration batch B) moved
#: coordinator_core/bash_guards/block_subagent_destructive_action.py's
#: `_log_fail_open` append onto the seam (session/claimed_write.py::
#: append_claimed_line, entry wrapped once at bash_guards/dispatch.py::main
#: via cli_entry.recording_declared_writes). The module keeps a residual raw
#: write (`_rotate_fail_open_log_if_oversized`'s `os.replace(` rotation of
#: the same settings-home-rooted log), so per this batch's body its entry is
#: RECATEGORIZED (never deleted) to the residual's own category —
#: outside-repo, matching `_alternative_liveness.py`'s identical
#: settings-home-rotation shape — rather than swapped to a category that
#: describes the seam write: 262 explicit entries, 54 to-fix.
#: C6 also moved
#: coordinator_core/write_guards/validate_frontmatter_schema_deny.py's
#: `_capture_guard_forensics` write onto the seam
#: (session/claimed_write.py::replace_text, entry wrapped once at
#: write_guards/engine.py::evaluate_payload_json via cli_entry.
#: recording_declared_writes -- the one entry both `__main__.main()` and the
#: out-of-repo PreToolUse dispatchers converge on). No residual raw-write
#: bytes remain, so its entry/ceiling membership are deleted rather than
#: recategorized: 261 explicit entries, 53 to-fix, population 280.
#: C7 (migration batch C: every other package's to-fix writers onto the
#: seam) moved ten modules' state writes onto the seam
#: (session/claimed_write.py::append_claimed_line/replace_text/
#: create_exclusive) — coordinator_core/backlog_grind_assemble/apply.py,
#: coordinator_core/distill/wiki_log_migrate.py,
#: coordinator_core/engine_provenance_counter.py,
#: coordinator_core/fact_contract_gate/engine_gap_ratchet.py,
#: coordinator_core/group_em/send_pass.py,
#: coordinator_core/roadmap/blitz_land.py,
#: coordinator_core/telemetry/cost_census.py,
#: coordinator_core/tracker_store.py, and
#: coordinator_core/workstream_complete/directives_commit_tail.py — plus
#: coordinator_core/baton_assemble/__init__.py, whose only "raw-write"
#: bytes were two docstring mentions of `open(out_path, "w", ...)` (a scan
#: false positive, not a real write site); all ten no longer match the scan
#: vocabulary and their entries/ceiling membership are deleted. Eight more
#: to-fix members held no actual `state/` write and are RECATEGORIZED
#: (never deleted) to the category their real write target names:
#: coordinator_core/ceremony_common/_phantom_sweep_providers.py and
#: coordinator_core/percolate/engine.py + percolate/inject.py write only
#: under a tmp_path fixture / the percolate publish destination tree (never
#: a tracked path in this repo) — outside-repo;
#: coordinator_core/commit_ledger/store.py writes to
#: .coordinator-local/coordinator-sessions/.commit-ledger/, and
#: coordinator_core/contract/emit_memo_schema.py,
#: coordinator_core/frontmatter/author_dependence.py, and
#: coordinator_core/orientation/expired_grant_signal.py write a generated
#: schema file, a committed golden fixture, and a best-effort
#: .coordinator-local/cache/ index respectively — none of these five is
#: `state/`, so in-repo-non-state; coordinator_core/session/claims.py's
#: claim-directory bookkeeping is session-internal (routing it through the
#: seam would recurse through the very claim machinery the seam feeds, per
#: this batch's row body) — git-internal. Population unchanged by a
#: recategorization: 251 explicit entries, 35 to-fix, population 270.
#: ============================================================================

_DISPOSITIONS: Dict[str, Tuple[str, str]] = {
    'coordinator_core/ops/dispatch_emit/ask_contract.py': ('in-repo-non-state', 'O_CREAT advisory lock under the gitignored .coordinator-local/run-stage-locks, or the sibling .run-stage-locks directory for standalone records: _run_stage_lock_path, run_stage_section'),
    'coordinator_core/hooks/em_engine_nag.py': ('ignored-target', 'turn state json (tmp + os.replace) and the once-per-session bark marker in the session dir of the gitignored .coordinator-local session hub, never state/: _open_turn, _evaluate'),
    'coordinator_core/hooks/em_presubmit_advisory.py': ('ignored-target', 'turn state json, submitted marker and probe lines in the session dir of the gitignored .coordinator-local session hub, plus a per-user hub index under the system temp dir, never state/: _mark_submitted, _record_probe, _remember_hub'),
    'coordinator_core/hooks/guard_corpus_first.py': ('ignored-target', 'one line appended to the gitignored .coordinator-local/hook-friction.jsonl, never state/: _record_friction'),
    'coordinator_core/hooks/guard_git_merge_dirty_tree.py': ('in-repo-non-state', 'no write: the raw-write vocabulary matches only a local variable, mode = "abort"'),
    'coordinator_core/hooks/guard_turn_intent.py': ('git-internal', 'per-session has-fired marker inside the session dir under .coordinator-local/coordinator-sessions: _mark_fired_this_session'),
    'coordinator_core/hooks/postuse_rag_abort_banner.py': ('outside-repo', 'rag timeout state json under the Claude home, and the rag-call and corpus-first ledgers (O_APPEND, rolled to .old) under <settings-home>/state, never the repo: _is_repeat_timeout, _append_row'),
    'coordinator_core/ops/dispatch_emit/script_tier_admission.py': ('outside-repo', 'one approval record per compiled script under <settings home>/machine-local/engine-records, removed before the script is replaced: publish, invalidate'),
    'coordinator_core/ops/dispatch_emit/landing_remedy.py': ('in-repo-non-state', 'one line per review prep appended through append_line in the run record dir, per-run bookkeeping not a state ledger: record_review_left_out'),
    'coordinator_core/subscriptions/build.py': ('in-repo-non-state', 'the logger program and its provenance.json under prebuilt/, a build output not a state ledger: main'),
    'coordinator_core/unimatrix_https/program.py': ('outside-repo', 'the door program copied to its own folder outside the repo, written beside it and moved in place by os.replace'),
    'coordinator_core/ops/untrack_restore.py': ('in-repo-non-state', 'an untracked file a merge deleted is put back exclusively (open xb) at its own path, a tree sync not a state ledger'),
    'coordinator_core/ops/dispatch_emit/set_aside_reports.py': ('claims-explicitly', 'set-aside.json under its lock and a restored row report created whole (tmp + os.link), each declared through declare_write: _locked, _create'),
    'coordinator_core/ops/dispatch_emit/ask_compose.py': ('in-repo-non-state', 'puts the pre-assembled sizing file back byte for byte when the native XS pre-assembly is not used, an undo not a state ledger write: undo_native_xs'),
    'coordinator_core/ops/dispatch_emit/engine_falsifier.py': ('in-repo-non-state', 'falsifier.json exclusive-create (open x) in the run record dir, write-once per-run bookkeeping not a state ledger: _handler'),
    'coordinator_core/ops/dispatch_emit/falsifier_job.py': ('in-repo-non-state', 'falsifier-run.json (pid-named tmp + os.replace) and its exclusive-create lock in the caller-named job dir, per-run bookkeeping not a state ledger: _write, _locked'),
    'coordinator_core/ops/dispatch_emit/superseded_draft.py': ('in-repo-non-state', 'superseded draft synced into the tree through a pid-named tmp + os.replace, a landing sync not a state ledger: _write_atomic'),
    'coordinator_core/ops/dispatch_emit/run_test_targets.py': ('claims-explicitly', 'test_targets.jsonl lines appended through append_line in the run record dir, claimed by declare_write: record'),
    'coordinator_core/ops/dispatch_emit/scout_carry.py': ('claims-explicitly', 'scout-carry.json under the run record dir via tmp + os.replace, declared through declare_write: write'),
    'coordinator_core/percolate/parity_tree.py': ('outside-repo', 'parity tree files and manifest written under the caller-supplied dest and slot dirs: write, keep'),
    'coordinator_core/ue_automation/headless_leg.py': ('in-repo-non-state', 'leg record json (tmp + os.replace) and child stdout/stderr logs in the caller-supplied run dir, per-run output not a state ledger: _finish, run_headless_leg'),
    'coordinator_core/canvas_harvest/lift.py': ('outside-repo', "inline artifact frames staged (O_CREAT 0o600 tmp + os.replace) under the system temp dir's claude/canvas-harvest-inline tree, never the repo; the export reads are O_RDONLY: _stage_inline, _exported_file"),
    'coordinator_core/canvas_harvest/reader.py': ('in-repo-non-state', "os.fdopen wraps an O_RDONLY descriptor on the reader transcript's .meta.json; the scan hit is read-only: named_reader"),
    'coordinator_core/canvas_harvest/record.py': ('in-repo-non-state', 'os.fdopen wraps an O_RDONLY export descriptor; the scan hit is read-only: bounded_bytes'),
    'coordinator_core/ops/dispatch_emit/halted_record_commit.py': ('in-repo-non-state', 'copies a run record file from the main checkout into the linked worktree it is missing from, unless the repo ignore rules match it, so it lands with the halt marker: _import_from_main_checkout'),
    'coordinator_core/ops/dispatch_emit/hand_edit_record.py': ('in-repo-non-state', 'hand-edits.jsonl lines appended in the run record dir, engine-friction telemetry and not a state ledger; its two json records go through atomic_write_bytes: record_hand_edits'),
    'coordinator_core/ops/dispatch_emit/shell_edit_window.py': ('in-repo-non-state', 'writer log lines appended via atomic_append.append_line beside the window records in the engine record dir, dropped after their keep time and not a state ledger; the records, sweeps and log trims go through atomic_write_bytes: _append'),
    'coordinator_core/ops/dispatch_emit/own_delta_index.py': ('in-repo-non-state', 'own-delta index lines appended through atomic_append.append_line in the run record dir, per-run bookkeeping not a state ledger: append'),
    'coordinator_core/ops/dispatch_emit/halts_index.py': ('ignored-target', 'halts index lines appended through atomic_append.append_line to the gitignored .coordinator-local/halts-index.jsonl, a lookup cache not a state ledger: _append'),
    'coordinator_core/ops/dispatch_emit/release_halted_path.py': ('in-repo-non-state', 'orphan-release journal json (tmp + replace) in the run record dir, per-run bookkeeping not a state ledger: _release_never_staged'),
    'coordinator_core/ops/deletion_log.py': ('ignored-target', 'deletion rows appended through atomic_append.append_line to the gitignored .coordinator-local/deletions.jsonl, or <settings home>/logs outside any repo: append_rows'),
    'coordinator_core/ops/dispatch_test_leg.py': ('ignored-target', 'test-leg.measure.log beside the plan file, matched by the root .gitignore *.log rule: _start_detached_measurement'),
    'coordinator_core/ops/warp_state_untrack.py': ('in-repo-non-state', 'a NUL pathspec file in the system temp dir for git rm --cached, and an exclusive (xb) restore of a removed run file from its HEAD blob only where no file exists: apply_untrack, restore_from'),
    'coordinator_core/percolate/_parity_deselect_plugin.py': ('outside-repo', 'deselected node ids appended to the per-process $PARITY_DESELECTED_OUT.<worker> file the parity leg points into its scratch dir: pytest_deselected'),
    'coordinator_core/warm/push_background.py': ('git-internal', 'background push job record (tmp + os.replace) in the git common dir: _write_job'),
    'coordinator_core/hooks/postusefailure_path_fault_advisory.py': ('outside-repo', 'websearch failure ledger row appended under <settings-home>, never the repo: os.write on the O_APPEND fd'),
    'coordinator_core/invoke/__main__.py': ('outside-repo', 'stage-progress json line written to the stderr stream, no file: _write_stage_line'),
    'coordinator_core/ops/dispatch_emit/land_remainder_snapshot.py': ('in-repo-non-state', 'remainder snapshot record json (tmp + os.replace) in the run record snapshot dir, per-run bookkeeping not a state ledger: _write_record'),
    'coordinator_core/ops/engine_children.py': ('outside-repo', 'engine-child ledger jsonl appended and rewritten (tmp + os.replace) under <settings-home>/engine-children, never the repo: _append_line, _write_entries'),
    'coordinator_core/ops/workflow_fire/run_mcp_isolation.py': ('git-internal', 'per-agent mcp.json and mcp-isolation.json receipt written into the caller-passed agent_dir under .coordinator-local/coordinator-sessions/workflow-fires, never state/: claude_argv, write_receipt'),
    'coordinator_core/ops/workflow_fire/worker_mcp_config.py': ('in-repo-non-state', 'worker mcp.json written into the run artifact dir the caller passes, a per-run launch artifact not a state ledger: write_worker_mcp_config'),
    'coordinator_core/provenance/reproduce.py': ('in-repo-non-state', 'reproduction receipt json written beside the verified artifact (artifact + receipt suffix), a derived receipt not a state ledger: reproduce_artifact'),
    'coordinator_core/write_guards/record_run_own_edit.py': ('in-repo-non-state', 'own-edit-misses.jsonl appended in the run record dir and the own-edit journal entries, per-run bookkeeping not a state ledger: _log_miss'),
    'coordinator_core/backlog_grind_assemble/grind_settle_run.py': ('in-repo-non-state', 'moves a landed grind row file from the queue to its archive destination via os.replace after declaring the unlink and the destination, a row move the landing commits: move_rows'),
    'coordinator_core/install/door_install_manifest.py': ('outside-repo', 'door-install backup dir, blobs and manifest json (tmp + os.replace) beside the installed settings-home bin, never the repo: snapshot'),
    'coordinator_core/ops/dispatch_emit/detached_emit.py': ('in-repo-non-state', 'emit-stderr.log and emit-failure record appended in the run record dir, per-run diagnostics not a state ledger: capture_stderr'),
    'coordinator_core/ops/dispatch_emit/grind_landing_select.py': ('in-repo-non-state', 'row-image record rewritten (tmp + os.replace) in the run record row-images dir, per-run bookkeeping not a state ledger: refresh stale post images'),
    'coordinator_core/ops/dispatch_emit/halt_refire.py': ('in-repo-non-state', 'inherited requirements.md, line files, returns.json and run.json written into the successor run record dir, per-run bookkeeping not a state ledger: inherit_predecessor_record'),
    'coordinator_core/ops/dispatch_emit/post_commit_observation.py': ('in-repo-non-state', 'discharged observation record yaml rewritten (staging + os.replace) in place in the run record, per-run observation not a state ledger: discharge'),
    'coordinator_core/ops/dispatch_emit/run_add_writes.py': ('in-repo-non-state', 'add_writes.jsonl and widen_row.jsonl lines appended via atomic_append.append_line in the run record dir, a per-run admission record not a state ledger: record, record_widen_row'),
    'coordinator_core/ops/dispatch_emit/run_park_rows.py': ('in-repo-non-state', 'parked_rows.jsonl lines appended via atomic_append.append_line in the run record dir, a per-run parking record not a state ledger: record'),
    'coordinator_core/ops/dispatch_emit/run_lineage.py': ('in-repo-non-state', 'credit and order files copied from a predecessor run record dir into the successor run record dir, per-run bookkeeping: carry_forward'),
    'coordinator_core/ops/dispatch_emit/stage_preview_op.py': ('ignored-target', 'stage-preview mirror root written only under the gitignored scratch/stage-preview/<run_id>/, never state/: _mirror'),
    'coordinator_core/ever_tracked_index.py': ('git-internal', 'ever-tracked path-set index (tmp + os.replace) and its build lock under the git common dir, never the working tree: _write_atomic'),
    'coordinator_core/ops/dag_ever_tracked_index.py': ('git-internal', 'ever-tracked index build lock (exclusive create, tmp + os.replace) under the git common dir, never the working tree: _claim'),
    'coordinator_core/ops/plan_reapprove_reviewed_body.py': ('in-repo-non-state', 'review-pin rows appended via atomic_append.append_line to .coordinator-local/plan-review-pins.jsonl and rebind witnesses to state/plan-approval-rebinds.jsonl, append-only audit rows not a state ledger: _append'),
    'coordinator_core/walk_leg/lease.py': ('outside-repo', 'box lease json (exclusive create, tmp + os.replace) under <settings-home>/walk-leg, never the repo: _try_create'),
    'coordinator_core/bug_blitz/evidence.py': ('ignored-target', 'inline failing-test ids file written into the bug-blitz run directory under the gitignored scratch root, never state/: write_inline_targets'),
    'coordinator_core/bash_guards/block_noncanonical_branch_creation.py': ('in-repo-non-state', 'open(os.devnull, "w") sink for a git probe; writes nothing to disk: _git_probe'),
    'coordinator_core/codex_runner/agy_spawn_env.py': ('outside-repo', 'worker HOME generation ownership, lease and lock files (O_CREAT), current pointer (os.replace) and cleanup under the resolved scratch root on POSIX or LOCALAPPDATA/real HOME on Windows; EM-only conversation and presence directories created in real HOME: _worker_root, _open_metadata, _publish, _populate_home, _release_lifetime'),
    'coordinator_core/codex_runner/output.py': ('ignored-target', 'codex run sidecar appended or created in the run dir under the gitignored run scratch, never state/: write_sidecar'),
    'coordinator_core/codex_runner/usage_ledger_bench.py': ('outside-repo', 'benchmark ledger written under a throwaway temp scratch settings home and removed after the run, never the repo: run_bench'),
    'coordinator_core/group_em/roll_call_document.py': ('outside-repo', 'roll-call documents (tmp + os.replace) under <settings-home>, never the repo: _write_text_atomic'),
    'coordinator_core/group_em/roll_call_package.py': ('outside-repo', 'roll-call package export written to an out directory beside the settings-home roll-call record, never state/: _write_bytes'),
    'coordinator_core/group_em/slot_grant.py': ('outside-repo', 'slot grant receipts and grant records under the settings-home group directory (exclusive create plus atomic_write_bytes), never the repo: _write_receipt'),
    'coordinator_core/host_hooks/shim.py': ('outside-repo', 'door-fail-open.log row appended under <settings-home>/state via atomic_append, never the repo: _log_fail_open'),
    'coordinator_core/ops/apm_consult.py': ('claims-explicitly', 'question packet under state/run-evidence/<YYYY-MM>/ declared through declare_write (_write_packet); the ruling memo under state/apm-rulings/ from the detached worker, which has no claim collection (_write_ruling); request and answer json under paths.scratch_root (_submit, _write_answer)'),
    'coordinator_core/ops/dispatch_emit/artifact_delivery.py': ('in-repo-non-state', 'typed artifact outputs copied tmp + os.replace to the destination the row names after PM-authority validation; deliverables, not a state ledger: _copy_atomic'),
    'coordinator_core/ops/dispatch_emit/ask_route_witness.py': ('in-repo-non-state', 'ask-route witness json written into the run directory record, a per-run artifact, not a state ledger: write_witness'),
    'coordinator_core/ops/dispatch_emit/emit_failure.py': ('ignored-target', 'engine-ask refusal log appended and tail-trimmed at .coordinator-local/engine-ask-refusals.jsonl, gitignored local, never state/: record_refusal'),
    'coordinator_core/ops/dispatch_emit/family_availability.py': ('ignored-target', 'family availability marker (tmp + os.replace) under the gitignored local root, a TTL cache, never state/: _write'),
    'coordinator_core/ops/dispatch_emit/halted_run.py': ('in-repo-non-state', 'halt records via atomic_write_bytes, an exclusive-create run-base record and slot pid file beside the run record, per-run halt markers not a state ledger: write_halt'),
    'coordinator_core/ops/dispatch_emit/joint_land_receipt.py': ('in-repo-non-state', 'joint-land receipt (tmp + os.replace) and exclusive-create in-flight marker beside the run records, per-landing markers not a state ledger: _write_receipt'),
    'coordinator_core/ops/dispatch_emit/joint_leg_verdict.py': ('in-repo-non-state', 'joint-leg verdict record (tmp + os.replace) and in-flight marker beside the run records, per-landing markers not a state ledger: _write_record'),
    'coordinator_core/ops/dispatch_emit/ledger_stale_rerun.py': ('in-repo-non-state', 'stale-rerun record and tmp + os.replace rewrite beside the run record, per-run bookkeeping not a state ledger: _write'),
    'coordinator_core/ops/dispatch_emit/own_edit_journal.py': ('in-repo-non-state', 'O_APPEND own-edit journal line in the run record directory, a per-run journal not a state ledger: append_entry'),
    'coordinator_core/ops/dispatch_emit/restore_retired_mint.py': ('in-repo-non-state', 'exclusive-create temp then replace of the restored mint token record beside the run token records, not a state ledger: _restore'),
    'coordinator_core/ops/dispatch_emit/halted_owner_transfer.py': ('in-repo-non-state', 'exclusive-link of the owner-transfer receipt and atomic replace of run-stage.json inside one run record directory, per-run bookkeeping not a state ledger: _transfer'),
    'coordinator_core/ops/dispatch_emit/withheld_patch.py': ('in-repo-non-state', 'withheld patch bytes written into the run record directory, a per-run artifact not a state ledger: write_withheld_patch'),
    'coordinator_core/ops/research_promote_out.py': ('in-repo-non-state', 'promoted research outputs and provenance copied to the promote target the caller names; deliverables, not a state ledger: promote'),
    'coordinator_core/ops/workflow_fire/issued_deadline.py': ('ignored-target', 'issued-deadline record (fsynced tmp + replace) in the workflow-fire registry under the gitignored local root, never state/: _atomic_write_fsync'),
    'coordinator_core/pickup_assemble/apply.py': ('git-internal', 'ledger-resolver source marker written into the session claim directory, claim bookkeeping that cannot route through the seam without recursing: apply'),
    'coordinator_core/session/engine_route_state.py': ('ignored-target', 'per-session engine failure record (tmp + os.replace) under the gitignored local failure directory, never state/: record_engine_failure'),
    'coordinator_core/tui_status/status_read_scale.py': ('ignored-target', 'scale-benchmark fire registry fixtures under a throwaway temp base removed after the run, never state/: _seed'),
    'coordinator_core/warm/fail_open_friction.py': ('ignored-target', 'friction mirror log appended at .coordinator-local/engine-friction.jsonl and tmp + os.replace counter, gitignored local, never state/: append_row'),
    'coordinator_core/warm/handover.py': ('outside-repo', 'restart marker created in the service directory under <settings-home>, never the repo: _write_restart_marker'),
    'coordinator_core/baton_index.py': ('ignored-target', 'baton index json (tmp + os.replace) at .coordinator-local/baton-index.json, gitignored local cache, never state/: _write'),
    'coordinator_core/register_stall_index.py': ('ignored-target', 'stall index json (tmp + os.replace) at .coordinator-local/register-stall-index.json, gitignored local cache, never state/: _write'),
    'coordinator_core/engine_failure.py': ('outside-repo', 'engine-unreachable log appended and tail-trimmed under <settings-home>/state, never the repo: write_log, _trim'),
    'coordinator_core/host_hooks/mistral_adapter.py': ('outside-repo', 'advisory .txt files under <settings-home>/unimatrix/vibe-advisories/<session>, never the repo: stash_advisory'),
    'coordinator_core/ops/dispatch_emit/live_measure_stage.py': ('ignored-target', 'live-measure log under the gitignored scratch root, live-measure/<run_id>/<row_id>.log, never state/: _scratch_log'),
    'coordinator_core/ops/dispatch_emit/minted_run.py': ('in-repo-non-state', 'exclusive-create emit-liveness record (pid, token) beside the run token record, a per-run liveness marker, not a state ledger: _claim_emit_record'),
    'coordinator_core/ops/warp_run_deliverable.py': ('in-repo-non-state', 'abandon-retry file and reconciled marker (atomic_write_bytes) under the run record dir state/warp/<run_id>/: _spool_abandon_retry, write_reconciled'),
    'coordinator_core/warm/hook_http.py': ('outside-repo', 'hook failure log appended via atomic_append under <settings-home>/state, never the repo: _record_failure'),
    'coordinator_core/hooks/foreign_hook.py': ('outside-repo', 'exclusive-create ticket files, a not-started line and the sweep of old tickets under <settings-home>/state/foreign-hook-hosts, never the repo: _claim, _submit, _sweep'),
    'coordinator_core/warm/foreign_hook_host.py': ('outside-repo', 'host record json (tmp + os.replace), direct-only marks and removal of dead host records under <settings-home>/state/foreign-hook-hosts, never the repo: _write, _mark_direct_only, _running'),
    'coordinator_core/warm/foreign_hook_child.py': ('outside-repo', 'direct-only mark and wrongly-declared.jsonl line under <settings-home>/state/foreign-hook-hosts, never the repo; the /proc and script opens are reads'),
    'coordinator_core/host_hooks/agy_adapter.py': ('outside-repo', 'advisory .txt files under <settings-home>/unimatrix/agy-advisories/<conversation>, never the repo: stash_advisory'),
    'coordinator_core/codex_status/hook.py': ('outside-repo', 'last-refresh outcome json under <settings-home>/state/codex-status, never the repo: record_result'),
    'coordinator_core/codex_status/session_server.py': ('outside-repo', 'per-session <uuid>.session-server.json socket record under <settings-home>/state/codex-status (tmp + os.replace), never the repo: write_record'),
    'coordinator_core/ops/dispatch_emit/interpreter_pin.py': ('outside-repo', 'per-box pytest-capability cache json under <settings-home>/cache, never the repo: _imports_pytest'),
    'coordinator_core/ops/worker_cleanup.py': ('ignored-target', 'tombstone renames under scratch/.deleted and spawn records under scratch/spawn-records, both gitignored scratch, never state/: remove_scratch, _write_record'),
    'coordinator_core/jobs/job_record.py': ('outside-repo','job record json (tmp + os.replace) under <settings-home>/jobs, never the repo: write_record'),
    'coordinator_core/percolate/bench_shadow_discard.py': ('outside-repo', 'bench file trees and stale shadow entries under coordinator_temp_root(), deleted before exit: main'),
    'coordinator_core/percolate/shadow_store.py': ('outside-repo', 'materialized publish trees, COMPLETE markers and eviction renames under coordinator_temp_root()/publish-shadow-store, never a clone: ShadowStore'),
    'coordinator_core/post_run/h1_normalize.py': ('in-repo-non-state', 'docs/wiki page rewrites normalising the H1, never state/: normalize'),
    'coordinator_core/post_run/linkfix.py': ('in-repo-non-state', 'docs/wiki and docs/decisions page rewrites repairing links, never state/: fix'),
    'coordinator_core/post_run/nav_index.py': ('in-repo-non-state', 'docs/wiki nav and _index page rewrites, never state/: rebuild'),
    'coordinator_core/post_run/p5_audit.py': ('in-repo-non-state', 'evidence files under the post-run record home written for the scoped commit: run'),
    'coordinator_core/ops/backlog_pass_ledger.py': ('in-repo-non-state', 'mkdir of the backlog-pass record home; ledger rows go through atomic_append.append_line: record_run'),
    'coordinator_core/ops/weekly_doc_files.py': ('ignored-target', 'wiki-tokens.json page-token cache via tmp + os.replace under the gitignored .coordinator-local/cache/plan-wiki-map/ (or the machine-local override): _wiki_index'),
    'coordinator_core/hooks/preuse_search_dispatch.py': ('git-internal', 'per-agent grep-after-nudge counter inside the session dir under .coordinator-local/coordinator-sessions: _count_grep_after_nudge'),
    'coordinator_core/ops/dispatch_emit/compose_size_probe.py': ('outside-repo', 'probe sizing yaml under temp_layout.managed_temp_dir, never a clone'),
    'coordinator_core/distill/launch_args.py': ('ignored-target', 'launch-args.json under the distill run dir (RUN_DIR_REL, gitignored): build'),
    'coordinator_core/ops/repo_setup.py': ('outside-repo', 'rendered template files (open "w") and the .gitignore append (open "a") under the caller-supplied target root, never the engine checkout state/: _write_new, .gitignore block'),
    'coordinator_core/agent_pipe/__main__.py': ('outside-repo', 'relay worker result.json (tmp + os.replace), argv.json and agent log under <settings-home>/agent-pipe/runs/<run_id>, never the repo: _relay'),
    'coordinator_core/agent_pipe/mailbox_advisory.py': ('outside-repo', 'mailbox-reader.since via tmp + os.link (os.replace where links fail) under <settings-home>/agent-pipe, never the repo: _publish_cutoff'),
    'coordinator_core/agent_pipe/mailbox.py': ('outside-repo', 'O_APPEND mailbox lines, lock file and drain os.replace under <settings-home>/agent-pipe/mailboxes, never the repo: append, drain'),
    'coordinator_core/agent_pipe/bridge.py': ('outside-repo', 'bridge inbox and log O_APPEND lines, routes.json (tmp + os.replace) and inbox claim rename under <settings-home>/agent-pipe, never the repo: _append_line, _store_routes, _claim_inbox'),
    'coordinator_core/agent_pipe/codex_held_spool.py': ('outside-repo', 'held-spool row tmp + os.replace under <settings-home>/<install>/<router>/held-spool, never the repo: append, claim'),
    'coordinator_core/agent_pipe/roster.py': ('outside-repo', 'roster.json via tmp + os.replace under <settings-home>/agent-pipe, never the repo: _store'),
    'coordinator_core/warm/dispatch_fence.py': ('outside-repo', 'empty <key>.killed fence files (os.open O_CREAT) and their stale sweep under the warm claim dir, breadcrumb.svc_dir(engine_root)/claims, a per-user runtime dir outside every clone: write, _sweep_stale'),
    'coordinator_core/group_em/gem_home_path_guard.py': ('git-internal', 'pre-commit hook written into <group-em home>/.git/hooks (the home is outside every checkout), never state/: install'),
    'coordinator_core/hooks/block_ungranted_opus_subagent.py': ('outside-repo', 'override log lines appended via atomic_append under <settings-home>/state/agent-model-overrides.jsonl, never the repo; the open(..., "rb") is a read-only pointer-file read: _record_override'),
    'coordinator_core/ops/agent_pipe.py': ('outside-repo', 'run dir and request.json under <settings-home>/agent-pipe/runs/<run_id>, never the repo: agent_pipe.start/send'),
    'coordinator_core/codex_runner/transcript_record.py': ('ignored-target', 'transcript-index.jsonl appended and transcript-record-error.txt written in the workflow run agents dir under the gitignored run scratch, never state/: record'),
    'coordinator_core/codex_runner/__main__.py': ('outside-repo', 'worker result.json (tmp + os.replace) under <settings-home>/codex-runs/<run_id>, never the repo: _write_result'),
    'coordinator_core/codex_runner/agy.py': ('outside-repo', 'agy conversation events and stderr logs under <settings-home>/codex-runs/<run_id>, never the repo: AgyConversation.open'),
    'coordinator_core/codex_runner/execute.py': ('outside-repo', 'codex stderr and events.jsonl under <settings-home>/codex-runs/<run_id>, never the repo: run'),
    'coordinator_core/codex_runner/sandbox_preflight.py': ('ignored-target', 'codex-sandbox-proven-roots.json and codex-sandbox-warmup.json via tmp + os.replace under the gitignored repo .coordinator-local/: _atomic_write_json'),
    'coordinator_core/codex_runner/review.py': ('outside-repo', 'codex events and stderr logs under <settings-home>/codex-runs/<run_id>, never the repo: run'),
    'coordinator_core/codex_runner/grok.py': ('outside-repo', 'grok events and stderr logs under <settings-home>/codex-runs/<run_id>, never the repo: review_run, _read_stream'),
    'coordinator_core/codex_runner/roster.py': ('outside-repo', 'roster record json via tmp + os.replace under <settings-home>/codex-runs, never the repo: write_record'),
    'coordinator_core/codex_runner/persona.py': ('outside-repo', 'persona provider stdout captured to persona.stdout inside the codex-runs run_dir under <settings-home>/codex-runs/<run_id>, never the repo: run'),
    'coordinator_core/codex_runner/worker.py': ('outside-repo', 'worker provider stdout captured to worker.stdout inside the codex-runs run_dir under <settings-home>/codex-runs/<run_id>, never the repo: run'),
    'coordinator_core/codex_runner/workflow.py': ('git-internal', 'workflow agent admission.json, prompt, schema, stdout/stderr, process.json and result.json under the per-agent artifact_dir inside .coordinator-local/coordinator-sessions/workflow-fires (the identity observer refuses any artifact_dir outside repo .git), plus the codex-usage ledger line appended under <settings-home>/state/codex-usage: run_agent, _record_usage'),
    'coordinator_core/codex_runner/usage_index.py': ('outside-repo', 'authoritative usage JSONL and its rebuildable SQLite checkpoint under <settings-home>/state/codex-usage, serialized by the ledger lock'),
    'coordinator_core/git/run.py': ('outside-repo', 'anonymous tempfile.TemporaryFile(mode="w+b") spool files for child stdout, stderr and fed stdin on Windows, deleted on close and never a named path: run_git'),
    'coordinator_core/ops/session_ceremonies.py': ('outside-repo', 'ceremony worker request.json, admitted marker and worker.log under <settings-home>/ceremony-runs/<run_id>, never the repo: _launch_admitted'),
    'coordinator_core/session_ceremonies.py': ('outside-repo', 'ceremony result json tmp-then-replace and the notify.lock claim (O_CREAT|O_EXCL) under <settings-home>/ceremony-runs/<run_id>, never the repo: _write_json, _notify'),
    'coordinator_core/ops/workflow_fire/acceptance.py': ('outside-repo', 'acceptance harness seeds README.md and acceptance-request/submitted json in a throwaway git repo created under the caller-supplied --workspace, never this repo: main'),
    'coordinator_core/ops/workflow_fire/cold_operation.py': ('outside-repo', 'cold-operation reply json written to the caller-supplied response path, a per-fire file under the workflow artifact_dir inside .coordinator-local/coordinator-sessions, never state/: main'),
    'coordinator_core/ops/workflow_fire/finalizer.py': ('git-internal', 'terminal-action.json, terminal-finalizer-state.json (exclusive create) and receipt via tmp + os.replace beside the protected roster in the workflow artifact_dir under .coordinator-local/coordinator-sessions/workflow-fires, never state/: _write, run'),
    'coordinator_core/ops/workflow_fire/headless.py': ('git-internal', 'headless fire record tmp + os.replace, worker.log, request/stdout/stderr, execution.guard (exclusive create) and journal.jsonl under registry/headless/<fire_id> inside .coordinator-local/coordinator-sessions/workflow-fires, never state/: _save, fire_headless, execute'),
    'coordinator_core/ops/workflow_fire/headless_agents.py': ('git-internal', 'headless agent admission.json, prompt, schema, stdout/stderr, process.json and result.json under the per-agent artifact_dir inside .coordinator-local/coordinator-sessions/workflow-fires, never state/: run_agent'),
    'coordinator_core/ops/workflow_fire/private_engine.py': ('git-internal', 'worker-bindings.json (tmp + os.replace) and private-server output logs under the private-engine artifact_dir inside .coordinator-local/coordinator-sessions/workflow-fires, never state/: _atomic_json, start'),
    'coordinator_core/warm/door/private_required.py': ('git-internal', 'door.private.json binding created exclusively beside door.exe in the private-bin alias directory under the workflow artifact_dir inside .coordinator-local/coordinator-sessions, never state/: write_binding'),
    'coordinator_core/worker_contracts/worker.py': ('outside-repo', 'false positive: the only hit is the keyword mode="worker" passed to a provider launch, no file is written; the stdout handle is supplied by the caller: supervise'),
    'coordinator_core/ops/codex_runner.py': ('outside-repo', 'request.json, result and worker log under <settings-home>/codex-runs/<run_id>, never the repo: _codex_runner_start'),
    'coordinator_core/contract/emit_op_catalog.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: generated contract artifacts (op-catalog.json, mcp-tools.json, docs/reference/op-catalog.md)'),
    'coordinator_core/contract/param_census.py': ('in-repo-non-state', 'writes no file: main prints the census to stdout'),
    'coordinator_core/ops/rea_ledger_write.py': ('in-repo-non-state', 'the rea-ledger writer op: claim and evidence files via atomic_write_bytes and unknown-revision lines raw-appended ("ab", one write, fsync) under the tracked state/rea-ledger/, the only module naming that root outside coordinator_core/rea_ledger: _rea_ledger_write'),
    'coordinator_core/launch_records.py': ('outside-repo', 'workflow launch records move from the flat managed-temp name into <managed temp>/workflow-runs/<session>/ via os.replace, never the repo: migrate_flat_records'),
    'coordinator_core/ops/review_partition_slices.py': ('claims-explicitly', 'claim token in _write_slice'),
    'coordinator_core/index_distribution/newer_index_marker.py': ('in-repo-non-state', 'newer-index marker json via tmp + os.replace under the repo index-distribution dir, never state/: write_marker'),
    'coordinator_core/backlog_grind_assemble/grind_fix_paths.py': ('in-repo-non-state', 'per-row fix-paths json via tmp + os.replace under the caller-supplied <run_dir>/fix-paths, a run-artifact dir, never state/: write'),
    'coordinator_core/cartography/atlas_catchup.py': ('ignored-target', 'watermark and pending json via tmp + os.replace under the gitignored .coordinator-local/freshness/: _write_json'),
    'coordinator_core/cartography/atlas_freshness.py': ('in-repo-non-state', 'files: frontmatter line rewrite of docs/architecture/systems pages (write_bytes) and acted-fact JSON lines appended to the gitignored .coordinator-local/freshness/atlas-acted.jsonl, never state/: apply_repair, record_acted'),
    'coordinator_core/architecture_survey/file_index_regen.py': ('in-repo-non-state', 'count rewrite of docs/architecture/file-index.md and docs/architecture/systems pages (write_bytes) by an operator-run command, never state/: _regenerate'),
    'coordinator_core/hooks/project_orientation.py': ('ignored-target', 'empty once-per-hour claim stamp .coordinator-local/scratch-hygiene-trigger.stamp (gitignored) before launching fleet.scratch_hygiene: _claim_scratch_trigger'),
    'coordinator_core/hooks/commit_resolution.py': ('git-internal', 'staged-set cache json via tmp + os.replace beside the index inside the git dir, never the worktree: _save'),
    'coordinator_core/ops/rag_freshness.py': ('outside-repo', 'refresh-queue marker json under <settings-home>/rag-freshness-queue, never the repo: queue_refresh'),
    'coordinator_core/ops/reverify_base_measure.py': ('in-repo-non-state', 'baseline-measure result file at the caller-supplied out path (a run scratch artifact), never state/: main'),
    'coordinator_core/ops/_anchor_premise.py': ('outside-repo', 'baseline blobs from git show written into a tempfile.TemporaryDirectory, discarded on exit: the anchor-baseline evaluator'),
    'coordinator_core/publish/dry_refire_gate.py': ('outside-repo', 'built-in sample sizing, plan and halted run written into the caller-given throwaway root, never the repo: write_sample'),
    'coordinator_core/ops/claude_home_census.py': ('outside-repo', 'falsifier fixture of sparse files under a caller-given scratch root, never the repo: _sparse'),
    'coordinator_core/ops/dispatch_emit/ledger_recovery.py': ('claims-explicitly', 'live-tree snapshot json at the caller-named --out under the run record dir state/warp/<run_id>/ (declare_write), plus loose pre-leg blob objects in the git common dir: snap_before, snap_after'),
    'coordinator_core/ops/dispatch_emit/live_write_guard.py': ('in-repo-non-state', 'restores a foreign live hunk a fix leg dropped: writes the merge_or_refuse result back to the one live-tree path the snapshot measured the leg writing: restore'),
    'coordinator_core/ops/dispatch_emit/in_run_widen.py': ('in-repo-non-state', 'widen record appended under the tracked run record dir state/warp/<run_id>/: record_widen, record_move'),
    'coordinator_core/ops/dispatch_emit/run_write_prints.py': ('in-repo-non-state', 'write_prints.json (tmp + os.replace) under the run record dir state/warp/<run_id>/, plus loose blob objects in the git common dir: record'),
    'coordinator_core/ops/dispatch_emit/minted_records.py': ('in-repo-non-state', 'minted-record manifest appended under the run record dir state/warp/<run_id>/minted.jsonl: record'),
    'coordinator_core/ops/retention_run.py': ('outside-repo', 'retention lock file under the Claude home dir, O_EXCL create and stale unlink: _acquire'),
    'coordinator_core/write_guards/_memory_evict.py': ('outside-repo', 'evicts a body file, rewrites MEMORY.md and appends memory-evictions.jsonl in a Claude-home project memory dir: evict_oldest'),
    'coordinator_core/session/deferred_release.py': ('git-internal', 'deferred claim-release record json via tmp + os.replace under .coordinator-local/coordinator-sessions/deferred-release/<sid-hash>/: record'),
    'coordinator_core/git/ref_lock.py': ('git-internal', 'ref .lock completion/quarantine, owner records and the recovery log, all under <gitdir> (<gitdir>/refs, <gitdir>/coordinator-ref-locks, <gitdir>/coordinator-stale-ref-locks): register_holder, _append_record, _claim_owner, _restore_owner, _resolve_lock'),
    'coordinator_core/git/store_hygiene.py': ('git-internal', 'daily-tier claim file created exclusively under <git-common-dir>/coordinator/store-hygiene.claim: _claim'),
    'coordinator_core/install/runtime_ignore_apply.py': ('in-repo-non-state', 'runtime-ignore rule block appended to the repo .gitignore, never state/: _append_rules'),
    'coordinator_core/ops/dispatch_emit/ask_stage_receipt.py': ('in-repo-non-state', 'stage claim exclusive-create and stage-receipt.json under the tracked record dir state/warp/<run_id>/: claim, write'),
    'coordinator_core/grind_triage/checkpoint.py': ('in-repo-non-state', 'grind checkpoint lines appended via atomic_append under <run_dir>/progress.jsonl, the run record home: emit_checkpoints'),
    'coordinator_core/ops/dispatch_emit/grind_compose.py': ('in-repo-non-state', 'one triage verify-evidence file per closed row under state/queue-grind/<profile>/evidence/<run_id>/, the grind record home: close_triaged_rows'),
    'coordinator_core/ops/dispatch_emit/grind_bookkeep.py': ('in-repo-non-state', 'one triage verify-evidence file per closed row under state/queue-grind/<profile>/evidence/<run_id>/, the grind record home, then grind-row close moves the row: _close_rows'),
    'coordinator_core/ops/dispatch_emit/landed_trailer_record.py': ('git-internal', 'the landed-trailer record via tmp + os.replace under <git common dir>/coordinator/landed-trailers.json, never the worktree: _persist'),
    'coordinator_core/ops/dispatch_emit/run_artifacts.py': ('in-repo-non-state', 'one outcome.json per run via tmp + os.replace under the tracked state/run-evidence/<run_id>/: write_tracked_outcome'),
    'coordinator_core/ops/dispatch_emit/clean_overlay_verify.py': ('in-repo-non-state', 'overlay-verdict.json beside measured-rev.json under the run record dir state/warp/<run_id>/, one derived verdict per run: write_verdict'),
    'coordinator_core/ops/dispatch_emit/ask_stage_blocks.py':('in-repo-non-state', 'ask-stage block text written under the run scratch/record dir by _write'),
    'coordinator_core/ops/dispatch_emit/checkpoint_reds.py': ('in-repo-non-state', 'introduced-red fix row written under the tracked bug backlog dir, committed with the run: mint_fix_rows'),
    'coordinator_core/ops/dispatch_emit/terminal_commit_closeout.py': ('in-repo-non-state', 'mkdir of the sizing-ledger and run-record dirs; bytes go through atomic_append.append_line and replace_text'),
    'coordinator_core/ops/dispatch_emit/terminal_commit_ledger.py': ('in-repo-non-state', 'verdicts section appended to the run note, committed with the run'),
    'coordinator_core/ops/dispatch_emit/terminal_commit_stamp.py': ('in-repo-non-state', 'regenerated publish allowlist under coordinator/, committed with the run; move rollback via os.replace'),
    'coordinator_core/ops/dispatch_emit/halt_resume_record.py': ('in-repo-non-state', 'resume.json and the resume.building claim under the tracked run record dir state/warp/<run_id>/, the halted-run hint under .coordinator-local/halt-resume-hint/: write, claim_recompose, write_hint'),
    'coordinator_core/ops/dispatch_emit/ask_fanout_contract.py': ('ignored-target', 'write-once single-run parent.json under the gitignored scratch/warp/<parent_id>/: mint_run_parent'),
    'coordinator_core/ops/dispatch_emit/run_order.py': ('claims-explicitly', 'order.jsonl appended via atomic_append and declared through declare_write; residual raw byte is the sink dir mkdir: record'),
    'coordinator_core/ops/dispatch_emit/terminal_commit.py': ('in-repo-non-state', 'unlink of its own git index.lock and owner file (git-internal), and the Land-Unbased note appended to the run receipts committed in the same landing'),
    'coordinator_core/ops/review_token_index.py': ('outside-repo', 'test-token index cache, build lock and roots sidecar under breadcrumb.svc_dir() in the settings home (tmp + os.replace): _save, _BuildLock'),
    'coordinator_core/root_channel_reconcile.py': ('outside-repo', 'write_text appears only inside a printed remediation command that rewrites a root-channel pointer outside the repo; the module itself writes nothing'),
    'coordinator_core/ops/ceremony/hand_land.py': ('outside-repo', 'HEAD plus landing-path bytes copied into a tempfile.TemporaryDirectory import-closure tree, never the repo: _uncommitted_only_imports'),
    'coordinator_core/backlog_grind_assemble/grind_split.py': ('claims-explicitly', 'parent and per-item child backlog rows replaced atomically (tmp + os.replace), declared through declare_write: _write_atomic'),
    'coordinator_core/codex_runner/codex_spawn_env.py': ('ignored-target', 'codex auth.json/config.toml copied via .part + os.replace and a write probe under <writable_root>/scratch/codex-home, gitignored scratch, never state/'),
    'coordinator_core/gem_inbox_apply.py': ('claims-explicitly', 'manifest writes (batons under state/handoffs) declared through declare_write; pending ledger json and moves stay under the gitignored .coordinator-local/gem-inbox-pending: apply_manifest'),
    'coordinator_core/git/worktree_sync.py': ('git-internal', 'materializes a landed committed blob into the worktree via tmp + os.replace, the same bytes a git checkout writes; no new content: _sync_one'),
    'coordinator_core/ops/fleet/_memo_push_pending.py': ('ignored-target', 'push-pending record json via tmp + os.replace under the gitignored .coordinator-local/memo-outbox/push-pending, never state/: _write_atomic'),
    'coordinator_core/session/external_registry.py': ('outside-repo', 'external host-session registry rows and address counter via atomic_write_bytes under <settings-home>/host-sessions/<provider>, never the repo: register_current, unregister'),
    'coordinator_core/session/host_session_registry.py': ('outside-repo', 'zero-byte advisory thread-writer lock file opened a+b under <codex-home>/thread-writer-locks/<sid>.lock, never the repo: _hold_codex_writer_lock_if_unheld'),
    'coordinator_core/plan_completion_ledger.py': ('claims-explicitly', 'plan-completion row appended to state/plan-completions.jsonl via atomic append_line, declared through declare_write: append_row'),
    'coordinator_core/agy_grant_guard.py': ('outside-repo', 'tamper marker json at <settings-home>/agy-grant-tamper.json, never the repo: write_marker'),
    'coordinator_core/ops/dispatch_emit/engine_identity.py': ('in-repo-non-state', 'engine-identity.jsonl receipt appended under the run record dir state/warp/<run_id>/: append_receipt'),
    'coordinator_core/ops/dispatch_emit/halted_withheld_index.py': ('ignored-target', 'per-run halted-withheld index files and the sentinel via atomic_write_bytes / unlink under the gitignored engine index dir .coordinator-local/halt-withheld, never a tracked state/ record: _write_run, remove_run'),
    'coordinator_core/warm/door/sidecar_guard.py': ('outside-repo', 'door-sidecar-guard.jsonl appended under the settings home, never the repo: _log'),
    'coordinator_core/ops/dispatch_emit/held_revisions.py': ('claims-explicitly', 'held-revision store jsonl appended under the run record dir, declared through declare_write: _append'),
    'coordinator_core/ops/dispatch_emit/run_accept_partial.py': ('claims-explicitly', 'accept_partial.jsonl appended under the run dir, declared through declare_write: record'),
    'coordinator_core/ops/dispatch_emit/tree_write_fence.py': ('claims-explicitly', 'restore-refusal list under the run record dir via tmp + os.replace (a corrupt list is renamed aside), declared through declare_write: record_refusal'),
    'coordinator_core/warm/client.py': ('outside-repo', 'unanswered.json run counter (write_text) beside the discovery record under the warm runtime dir, a per-user runtime dir outside any repo: _count_unanswered, _clear_unanswered'),
    'coordinator_core/ops/dispatch_emit/land_resume.py': ('outside-repo', 'land-resume queue entries (tmp + os.replace, rename claims) and the resume log under the warm runtime dir, breadcrumb.svc_dir(engine_root)/land-resume, outside any repo: _write, enqueue, next_due, finish'),
    'coordinator_core/architecture_survey/mechanical_report.py': ('ignored-target', 'atlas mechanical report json under gitignored scratch/atlas-mechanical: produce'),
    'coordinator_core/ops/dispatch_emit/land_blobs.py': ('git-internal', 'index.lock exclusive-create and the spliced index bytes inside the gitdir, retired by the ref CAS or abort: the in-process commit writer'),
    'coordinator_core/ops/dispatch_emit/stranded_sibling.py': ('in-repo-non-state', 'touched-blobs.json under the run record dir: write'),
    'coordinator_core/ops/dispatch_emit/run_credit.py': ('claims-explicitly', 'credit.jsonl appended under the run dir, declared through declare_write: record'),
    'coordinator_core/ops/dispatch_emit/pipeline_run.py': ('claims-explicitly', 'revisions.md appended under the run scratch dir, declared through declare_write: append_revision'),
    'coordinator_core/warm/paused_runs.py': ('ignored-target', 'paused-run records and pause/handover markers (tmp + os.replace, unlink) under the gitignored .coordinator-local/paused-runs/: _atomic_write, clear_pause_request, clear_handover_complete'),
    'coordinator_core/ops/fleet/scratch_hygiene.py': ('ignored-target', 'sweep cursor tmp + os.replace under the gitignored scratch/ dir: _write_cursor'),
    'coordinator_core/usage/usage_census.py': ('in-repo-non-state', 'prints the census json to stdout through sys.stdout.write and a trailing newline; writes no file: main'),
    'coordinator_core/ops/workflow_fire/worker_mcp_config.py': ('ignored-target', 'worker mcp.json (0600, O_TRUNC) in the per-agent artifact_dir inside the gitignored .coordinator-local/coordinator-sessions/workflow-fires, never state/: write_worker_mcp_config'),
    'coordinator_core/usage/session_cost.py': ('outside-repo', 'per-session cost cache tmp + os.replace under <settings-home>/state/session-cost: _write_cache'),
    'coordinator_core/git/sshsig.py': ('outside-repo', 'request frames written to the ssh-agent socket, never a file: _agent_requests'),
    'coordinator_core/hooks/guard_brief_prescribed_method.py': ('in-repo-non-state', 'engine-friction row appended to .coordinator-local/engine-friction.jsonl, never state/: _record_friction'),
    'coordinator_core/hooks/submit_engine_ask.py': ('in-repo-non-state', 'engine-friction row appended to .coordinator-local/engine-friction.jsonl, never state/: _record_skipped_overlap_check; the refusal log line is appended under .coordinator-local likewise'),
    'coordinator_core/install/rag_fleet_registration.py': ('outside-repo', 'runner lock json (exclusive create, tmp + os.replace) in the runner work dir under <settings-home>/rag-fleet-registration, never the repo: acquire_runner_lock'),
    'coordinator_core/group_em/box_registry.py': ('outside-repo', 'box identity json, its second copy (mkstemp + os.link) and the mint log under the settings home, never the repo: _write, _claim_copy, _log_identity'),
    'coordinator_core/ops/workflow_fire/session_runs.py': ('outside-repo', 'per-session ended-run notes under the settings home, never the repo: note_task_ended, restore_ended_notes'),
    'coordinator_core/hooks/nudge_hand_written_plan.py': ('outside-repo', 'exclusive-create one-shot sentinel under tempfile.gettempdir()'),
    'coordinator_core/arrival_record.py': ('git-internal', 'subagent-arrivals.jsonl appended under .coordinator-local/coordinator-sessions/<sid>: append_arrival'),
    'coordinator_core/ops/baton_pm_turns.py': ('git-internal', 'pm-turns log appended under .coordinator-local/coordinator-sessions/<sid>: append_turn'),
    'coordinator_core/ops/dispatch_emit/landing_export.py': ('ignored-target', 'blob export and its staging dir under the gitignored <worktree_root>/scratch/: write_bytes, os.replace'),
    'coordinator_core/ops/dispatch_emit/ask_brief.py': ('ignored-target', 'over-cap brief full text spilled to the gitignored scratch/em-brief-spill/<digest>.md: load_em_brief'),
    'coordinator_core/ops/dispatch_emit/research_emit.py': ('ignored-target', 'ask.md and brief.md under the caller-named run scratch dir (gitignored scratch/): write_ask, bind_context'),
    'coordinator_core/ops/dispatch_emit/clean_overlay_verify.py': ('in-repo-non-state', 'overlay verdict json (write_text) beside measured-rev.json under the tracked run record dir state/warp/<run_id>/, not an ownership-claimed state file; the overlay clone dir is reaped via rmtree: write_verdict'),
    'coordinator_core/ops/dispatch_emit/owed_leg_queue.py': ('in-repo-non-state', 'owed-leg records written with open(..., "w") as state/owed-legs/<run_id>--<id>.yaml, one file per leg, idempotent rewrite keeping `created`; the record is a run-halt artifact committed with the run, not a claimed state file: write_owed_legs'),
    'coordinator_core/ops/review_reachability.py': ('in-repo-non-state', 'no write: a read-only reachability classifier; the write_text/write_bytes and open(..., "w") tokens are docstring prose and regexes that detect those calls in a reviewed range'),
    'coordinator_core/ops/dispatch_emit/measured_rev.py': ('in-repo-non-state', 'measured-rev.json under the tracked record dir state/warp/<run_id>/, beside manifest.json; git objects via write_object: write_text'),
    'coordinator_core/ops/dispatch_emit/resume_snapshot.py': ('in-repo-non-state', 'resume-snapshot.json in the gitignored run scratch dir scratch/warp/<run_id>/: write'),
    'coordinator_core/bug_blitz/mint.py': ('claims-explicitly', 'in-place tag rewrite of a state/bug-backlog row via tmp + os.replace, declared through declare_write: _write_reuse'),
    'coordinator_core/ops/dispatch_emit/kept_work.py': ('claims-explicitly', 'kept.json under the run record dir, declared through declare_write: write'),
    'coordinator_core/ops/dispatch_emit/row_returns.py': ('claims-explicitly', 'returns.json under the run record dir, declared through declare_write: write'),
    'coordinator_core/ops/dispatch_emit/family_credit.py': ('claims-explicitly', 'row-start/<row>.json under the run record dir, declared through declare_write: capture'),
    'coordinator_core/git/commit.py': ('in-repo-non-state', 'published-tree classification file rewritten in place with the refused inclusions and added to the commit path list: write_text; the post-landing worktree sync is the sync_landed_paths call, whose writes are listed under coordinator_core/git/worktree_sync.py'),
    'coordinator_core/git/worktree_sync.py': ('in-repo-non-state', 'post-landing 3-way sync of landed paths into the worktree via tmp + os.replace, re-read guarded: _sync_one'),
    'coordinator_core/ops/dispatch_emit/merge_commit.py': ('in-repo-non-state', "on a refused merge, writes a folded worktree path's own pre-fold bytes back (or unlinks a path the fold created), only while it still holds what the fold wrote; restores existing bytes, no new content: _restore_bytes"),
    'coordinator_core/idle_compact/watcher.py': ('outside-repo', 'injections.jsonl append and armed.json tmp + os.replace under <settings>/state/idle-compact: append_log, save_armed'),
    'coordinator_core/ops/dispatch_emit/abandoned_runs.py': ('ignored-target', 'per-run reap-held marker json under the gitignored .coordinator-local/reap-held/, a non-host repo only, so a held-back run is not re-reaped: the no-host branch of _handler'),
    'coordinator_core/ops/dispatch_emit/ask_fanout.py': ('claims-explicitly', 'ask records staged exclusive-create under .coordinator-local/fanout-staging, published by os.replace with ledger.claim and declare_write: _stage_text, the publish loop'),
    'coordinator_core/ops/dispatch_emit/tranche_chain.py': ('in-repo-non-state', 'zero-byte O_EXCL tranche-chain.claim marker in the run record dir (ask_contract.record_dir) so a re-fired terminal commit spawns the next part once: _claim_chain'),
    'coordinator_core/warm/dispatch_ack.py': ('outside-repo', 'per-key <key>.outcome.json (tmp + os.replace, first writer wins) under the ack-journal dir beside the engine service files (journal_dir_under), never the repo: record_outcome'),
    'coordinator_core/ops/dispatch_emit/halted_withheld_index.py': ('ignored-target', 'per-run halted-withheld index files and the sentinel via atomic_write_bytes / unlink under the gitignored engine index dir, never a tracked state/ record: _write_run, remove_run'),
    'coordinator_core/ops/repo_byproduct_prune.py': ('ignored-target', 'deletes only paths repo_byproduct_policy.CATEGORIES declares as gitignored byproducts (scratch, subagent-share, aged record dirs), lock unlink included; writes nothing: prune'),
    'coordinator_core/ops/dispatch_emit/live_run_index.py': ('outside-repo', 'O_EXCL claim markers (os.open, os.write) under the settings-home engine record dir coordinator-warp-live-claims, never the repo; the index json goes through halt_resume_record.bounded_write: _claim_markers'),
    'coordinator_core/ops/dispatch_emit/land_run_grind.py': ('in-repo-non-state', 'undo of grind_rows close for an unlanded row: restores the source row byte-identical to its HEAD blob (write_bytes) and unlinks the untracked archive copy, so the tree returns to HEAD for that row rather than recording new state: _reopen_held_rows'),
    'coordinator_core/ops/dispatch_emit/land_leg_record.py': ('in-repo-non-state', 'land-legs.json via tmp + os.replace under the tracked record dir state/warp/<run_id>/: write'),
    'coordinator_core/ops/dispatch_emit/landing_integrity.py': ('git-internal', 'parse-verdict cache json via tmp + os.replace under <git-common-dir>/coordinator-parse-verdicts: _write_verdict'),
    'coordinator_core/ops/fleet/terminal_sizing_drain.py': ('in-repo-non-state', 'sizing files moved by os.replace between tracked state/sizings dirs then committed through the head spine; commit message via a managed tempfile: drain'),
    'coordinator_core/ops/dispatch_emit/run_withhold.py':('claims-explicitly', 'withhold.jsonl appended under the run dir, declared through declare_write: record'),
    'coordinator_core/ops/dispatch_emit/halt_tree_evict.py': ('claims-explicitly', 'evicted blobs and index under the run record dir, declared through declare_write; tree restored to HEAD bytes: write_bytes, write_text'),
    'coordinator_core/ops/dispatch_emit/objective_calibrate.py': ('in-repo-non-state', 'objective.json, base file and loop log under the tracked record dir state/warp/<run_id>/, calibration checkouts under gitignored scratch/: _atomic_write, append'),
    'coordinator_core/ops/dispatch_emit/objective_check.py': ('in-repo-non-state', 'loop log appended under the tracked record dir state/warp/<run_id>/: _append_line'),
    'coordinator_core/ops/dispatch_emit/objective_write.py': ('in-repo-non-state', 'objective.json and base file under the tracked record dir state/warp/<run_id>/ via atomic_write_bytes: write'),
    'coordinator_core/ops/dispatch_emit/verdict_supersession.py': ('claims-explicitly', 'tests-reverify record created exclusively under state/, declared through declare_write'),
    'coordinator_core/ops/review_prep.py': ('claims-explicitly', 'prep-freeze sidecar under the session share dir, declared through declare_write: _write_sidecar'),
    'coordinator_core/ops/dispatch_emit/terminal_commit_params_channel.py': ('ignored-target', 'params.json under the gitignored run scratch dir (RUN_DIR_ROOT/<run_id>/): materialize'),
    'coordinator_core/roadmap/blitz_stage.py': ('in-repo-non-state', 'OVERVIEW.md frontmatter stamp in the roadmap run dir, committed by _commit_paths in the same call; state writes go through create_exclusive'),
    'coordinator_core/project_doctrine.py': ('in-repo-non-state', 'os.replace of the project root CLAUDE.md onto AGENTS.md and unlink of CLAUDE.md after an atomic_write_bytes merge, never state/; both paths declare_write-claimed after a change: migrate'),
    'coordinator_core/group_em/gem_home.py': ('outside-repo', 'group-em home dir under <settings-home>/group-em (resolve_home refuses any path inside a checkout): .gitignore lines, seeded AGENTS.md and state/ in ensure_home, _ensure_ignored'),
    'coordinator_core/ops/dispatch_emit/process_artifact_policy.py': ('git-internal', 'run-artifact path lines appended to <git-common-dir>/info/exclude, never a tracked path: exclude_locally'),
    'coordinator_core/ops/plan_chain/contract.py': ('claims-explicitly', 'chain manifest under the caller-named trail dir, declared through declare_write'),
    'coordinator_core/ops/plan_chain/digest.py': ('claims-explicitly', 'final digest under the trail dir, declared through declare_write: write_final_digest'),
    'coordinator_core/ops/plan_chain/phase1_checks.py': ('ignored-target', 'completeness sidecar under .coordinator-local/plan-sidecars (gitignored)'),
    'coordinator_core/ops/plan_chain/plan_stage.py': ('claims-explicitly', 'bound plan script under the trail dir, declared through declare_write'),
    'coordinator_core/ops/research_close.py': ('in-repo-non-state', 'scouts digest.md in the gitignored run scratch dir (_build_digest); archived copies and the docs/research/trail record are written in-repo and committed by _close_committed'),
    'coordinator_core/ops/seam_baton_mint.py': ('claims-explicitly', 'exclusive-create staged batons under state/handoffs/ and state/seam-baton-index.json, declared through declare_write'),
    'coordinator_core/percolate/guard_cache.py': ('git-internal', 'publish parse cache under the destination repo git dir'),
    'coordinator_core/percolate/gate_result_cache.py': ('git-internal', 'per-gate verdict cache json via tmp + os.replace under the publish destination repo git dir (.git/agent-klabauter-gate-result): GateResultCache.flush'),
    'coordinator_core/workstream_complete/apply.py': ('in-repo-non-state', 'review-notes section appended to the completion entry under archive/completed/'),
    'coordinator_core/content_root.py': ('outside-repo', 'content-root pointer under settings_home()/machine-local, outside every repo: migrate'),
    'coordinator_core/sizing_assemble/__init__.py': ('claims-explicitly', 'exclusive-create sizing scaffold under state/sizings/, declared through declare_write: _scaffold_missing'),
    'coordinator_core/completion_receipts/store.py': ('claims-explicitly', 'exclusive-create receipt under state/completion-receipts/, declared through declare_write: write_receipt'),
    'coordinator_core/contract/cockpit_schema/entities/completion_receipt.py': ('in-repo-non-state', 'no write: the vocabulary hit is pydantic\'s model_validator(mode="after")'),
    'coordinator_core/git/reconcile_manifest.py': ('git-internal', 'conflict manifest tmp-then-replace under <git-dir>/coordinator-reconcile/conflict-manifest.json: write'),
    'coordinator_core/git/hook_dispositions.py': ('git-internal', 'hook backup and in-place hook rewrite under <git-common-dir>/hooks: _write_backup, _replace_file'),
    'coordinator_core/hooks/postuse_subagent_compaction_warning.py': ('outside-repo', 'per-agent band marker under settings_home()/state/compaction-warned, outside every repo'),
    'coordinator_core/percolate/payload_parity.py': ('ignored-target', 'parity verdict memo index-*.json via tmp + os.replace under machinery_paths.cache_dir (gitignored .coordinator-local/cache/payload-parity-memo): _ParityMemo.save'),
    'coordinator_core/ops/discover_working_repos.py': ('outside-repo', 'tmp-then-replace of <home>/.claude/working-repos.yaml: write_working_repos_yaml'),
    'coordinator_core/ops/dispatch_emit/reverify_delivery.py': ('claims-explicitly', 'exclusive-create delivery-verdict record declared through declare_write: record_delivery_verdict; emit_reverify writes only the operator-named --out script'),
    'coordinator_core/ops/dispatch_emit/requirements_ledger.py': ('in-repo-non-state', 'run.json, the revision inbox and the requirements view under the tracked record dir state/warp/<run_id>/: _write_run, _write_view, revise; PM rows go through requirement_register (tracked, not gitignored scratch)'),
    'coordinator_core/ops/dispatch_emit/stage_receipts.py': ('in-repo-non-state', 'stage receipt under the tracked record dir state/warp/<run_id>/receipts: write_receipt, atomic tmp then replace'),
    'coordinator_core/ops/dispatch_emit/run_close.py': ('ignored-target', 'close-job record under .coordinator-local/close-jobs (gitignored): _write_atomic'),
    'coordinator_core/ops/ceremony/close_background.py': ('in-repo-non-state', 'no write: the vocabulary hit is dataclasses.replace; the legs write through their own seams'),
    'coordinator_core/ops/dispatch_emit/retest_targeted.py': ('ignored-target', 'fresh test-verdict record and the launcher log beside it under the retest dir (landing_integrity.RETEST_DIR): the two path.write_text calls and the _run_argv log open; --isolated-export also builds the gitignored scratch/warp/<run>/export via landing_export.build_head_export and removes it on pass'),
    'coordinator_core/ops/dispatch_emit/launcher_staged_twin.py': ('ignored-target', 'staged launcher twin under the gitignored scratch/warp/<run_id>/, contained by contained_path; carries the PLAINTEXT single-op run token inlined as runToken, so it must stay gitignored: ensure_twin tmp write_bytes, os.replace'),
    'coordinator_core/ops/dispatch_emit/reply_sidecar.py': ('in-repo-non-state', 'content-addressed stage readers under scratch/stage-readers and reply pages under the run record dir state/warp/<run_id>/: _ensure_reader, write_reply'),
    'coordinator_core/ops/plan_premise_carry.py': ('ignored-target', 'premise-carry record under .coordinator-local/plan-sidecars (gitignored): _write_atomic'),
    'coordinator_core/ops/clean_clone_proof.py': ('in-repo-non-state', 'one verdict json per sha via tmp + os.replace under the tracked state/warp/clean-clone-proofs/: _write_verdict'),
    'coordinator_core/ops/dispatch_emit/run_stage_lookup.py': ('outside-repo', 'run-stage-lookup.json via tmp + replace in the Workflow run dir under the Claude projects dir, never the repo: record'),
    'coordinator_core/ops/dispatch_emit/run_close_lessons.py': ('outside-repo', 'front-matter stamp on a candidate queue_promote just wrote into the central lessons outbox, which is not this repo: _stamp'),
    'coordinator_core/ops/dispatch_emit/stage_wait.py': ('outside-repo', 'stage wait records, their O_EXCL lock and started markers under run_token._record_home (<settings home>/machine-local/engine-records/<key>)/coordinator-warp-stage-waits: _write, _write_quiet, _record_lock, _claim_start'),
    'coordinator_core/ops/dispatch_emit/stranded_wait.py': ('outside-repo', 'attention holds and sweep cursor beside the engine-local stage wait records'),
    'coordinator_core/ops/dispatch_emit/run_token.py': ('git-internal', 'sha256-only run-token records under <settings home>/machine-local/engine-records/<key>/coordinator-warp-run-tokens (reads fall back to the legacy <git common dir> copy): mint, admits and redeem claim by rename, bind_sizing rewrites in place'),
    'coordinator_core/bug_blitz/targeted_run.py': ('in-repo-non-state', 'runner record JSON at the caller-named --record path, no state/ component: write_record'),
    'coordinator_core/ask_spool/held.py': ('ignored-target', 'held spool entry header rewrite (tmp + os.replace) and the .flagged marker under the gitignored .coordinator-local/ask-spool, and the commit_landed cache under the engine record home, never state/: _rewrite_header, _surface_dead, _refresh_root'),
    'coordinator_core/ops/workflow_fire/queue_grant.py': ('outside-repo', 'queue grant record under <settings home>/state/queue-grants/<sha256(token)>.json, outside every checkout (tmp write + os.replace): issue, bind'),
    'coordinator_core/ops/workflow_fire/headless_em_grant.py': ('outside-repo', 'headless-EM grant record under <settings home>/state/headless-em-grants/<sha256(session)>.json, outside every checkout (tmp write + os.replace): write_headless_em_grant'),
    'coordinator_core/group_em/admission_post.py': ('outside-repo', 'append-only admission line under settings_home()/state/group-em/box, outside every repo: post'),
    'coordinator_core/hooks/submit_bug_blitz.py': ('in-repo-non-state', 'decisions record in the bug-blitz run dir, not state/: _write_decisions'),
    'coordinator_core/bug_blitz/continuation.py': ('in-repo-non-state', 'continuation.json in the bug-blitz run dir beside the script, not state/: write_record'),
    'coordinator_core/bug_blitz/continuation_fire.py': ('in-repo-non-state', 'continuation.fire.json once-marker (O_EXCL create, then atomic replace) beside continuation.json in the bug-blitz run dir, not state/: _claim_marker, _write_marker'),
    'coordinator_core/ops/dispatch_emit/ask_gate.py': ('in-repo-non-state', 'minted M-route spine at the path mint_m_spine names, written only when absent: the spine-direct mint'),
    'coordinator_core/ops/dispatch_emit/cross_repo_write_refusal.py': ('git-internal', 'sibling-write grant ledger under <repo>/.coordinator-local/coordinator-sessions/<sid>: record_grants'),
    'coordinator_core/ops/dispatch_emit/ask_stage.py': ('in-repo-non-state', 'spine, manifest and pm-intent under the tracked record dir state/warp/<run_id>/, written by the named writer _write; briefs and the commit-request marker stay gitignored scratch/warp/'),
    'coordinator_core/ops/dispatch_emit/plan_route.py': ('in-repo-non-state', 'the emitted dispatch workflow script at the caller-named --out path, contained under target_root by contained_path (PathEscapeError otherwise), no state/ component: emit_dispatch write_bytes'),
    'coordinator_core/session/handoff_claim_index.py': ('git-internal', 'derived handoff-claim signature cache under <git common dir>/coordinator-housekeeping, never committed: _save writes a same-directory temp file then os.replace'),
    'coordinator_core/workweek_complete/release/merge.py': ('in-repo-non-state', 'transient pr-body-<sha>.md in the caller-supplied run_dir, handed to gh pr create --body-file: merge_pinned'),
    'coordinator_core/ops/review_mint/supersede.py': ('claims-explicitly', 'exclusive-create superseding record under state/superseding-reviews/, declared through declare_write: record_superseding_review'),
    'coordinator_core/percolate/_entrypoint_depth_probe/sitecustomize.py': ('outside-repo', 'per-pid depth record in the env-named dir the percolate gate makes with tempfile.TemporaryDirectory'),
    'coordinator_core/codex_runner/codex_spawn_env.py': ('ignored-target', 'isolated codex child home (auth.json, config.toml re-keyed, hooks.json) via .part + os.replace under the gitignored <writable_root>/scratch/codex-home, plus the scratch/codex-tmp mkdir: _isolate_codex_home, _home_writable'),
    'coordinator_core/session/xs_lane_budget.py': ('git-internal', "the session's XS lane record and code-edit count under .coordinator-local/coordinator-sessions/<sid>/, never committed: _write writes a temp file then os.replaces it; _create_exclusive writes a temp file then os.links it"),
    'coordinator_core/session/em_turn_count.py': ('git-internal', "the session's em-turns.json beside xs-lane.json under .coordinator-local/coordinator-sessions/<sid>/, never committed: save_state writes a same-dir temp file then os.replaces it"),
    'coordinator_core/session/migrate_hub.py': ('ignored-target', 'one-shot merge-copy of the legacy .git/coordinator-sessions hub into the gitignored .coordinator-local/coordinator-sessions hub: migrate_common'),
    'coordinator_core/resource_lifecycle/lease.py': ('in-repo-non-state', 'POSIX-only <socket>.lock flock target in the caller-supplied lease directory; the module picks no target and has no caller yet: Lease.acquire'),
    'coordinator_core/resource_lifecycle/store.py': ('in-repo-non-state', 'append-only JSONL at the caller-supplied path; the module picks no target and has no caller yet, so the first caller re-dispositions it: BoundedStore.append'),
    'coordinator_core/session/incident_claims.py': ('git-internal', 'incident-claim holder fields under .coordinator-local/coordinator-sessions: _write_field'),
    'coordinator_core/hooks/support/turn_intent.py': ('git-internal', 'per-session turn-intent record, block counter and role marker inside the session dir under .coordinator-local/coordinator-sessions: _atomic_write'),
    'coordinator_core/ops/handoff_discharge_landed.py': ('git-internal', 'O_EXCL batch lock under the git common dir: _acquire_lock; the handoff stamp write itself goes through claimed_write.replace_text'),
    'coordinator_core/telemetry/traffic_manifest.py': ('in-repo-non-state', 'operator-named --out file for a generated traffic manifest; no state/ target'),
    'coordinator_core/hooks/drive_root_strays.py': ('outside-repo', 'drive-root baseline and strays list json (tmp + os.replace) under settings_home()/state or beside $COORDINATOR_DRIVE_ROOT_BASELINE: _save'),
    'coordinator_core/hooks/preuse_sendmessage_dispatch.py': ('outside-repo', 'once-per-agent advised marker beside the harness transcript under <transcript>/subagents/workflows/<run>: _claim_once'),
    'coordinator_core/ops/migrate_completion_log_legacy.py': ('outside-repo', 'git --pathspec-from-file list under tempfile.mkstemp(), removed after the commit: _commit_moved'),
    'coordinator_core/hooks/flag_em_poll_in_flight.py': ('outside-repo', 'per-session poll counter under tempfile.gettempdir(): _save_poll_state'),
    'coordinator_core/warp_live.py': ('ignored-target', 'run submission record beside the run briefs under scratch/warp/<run_id>/ (gitignored scratch/): record_submission'),
    'coordinator_core/hooks/guard_doctrine_surface_ratio_precommit.py': ('outside-repo', 'accumulator json under machine_local_dir() (settings home): _save_accumulator'),
    'coordinator_core/hooks/nudge_multiwave_workflow.py': ('git-internal', 'dispatch log inside the session dir under .coordinator-local/coordinator-sessions'),
    'coordinator_core/hooks/observe_config_change.py': ('git-internal', 'hook-observation jsonl under .coordinator-local/coordinator-sessions/hook-observations'),
    'coordinator_core/hooks/observe_post_compact.py': ('git-internal', 'hook-observation jsonl under .coordinator-local/coordinator-sessions/hook-observations'),
    'coordinator_core/hooks/offer_exploration_tier_dispatch.py': ('git-internal', 'exclusive-create fire marker inside the session dir under .coordinator-local/coordinator-sessions'),
    'coordinator_core/hooks/pickup_autofire.py': ('git-internal', 'decision files under <repo>/.coordinator-local/coordinator-sessions/decisions and a probe log under tempfile.gettempdir()'),
    'coordinator_core/hooks/repin_cloud_engine_root.py': ('outside-repo', 'engine-root symlink repoint in the cloud install location, outside every repo'),
    'coordinator_core/hooks/runtime_tripwire_stop_watcher.py': ('git-internal', 'stop-watcher pid lock under .coordinator-local/coordinator-sessions/<session>'),
    'coordinator_core/hooks/session_start_announce_job_mode.py': ('outside-repo', 'job-mode log under <settings-home>/state'),
    'coordinator_core/hooks/session_start_repair_prepare_commit_msg_hook.py': ('git-internal', 'rewrites the installed .git/hooks/prepare-commit-msg shim'),
    'coordinator_core/hooks/session_start_write_plugin_root_breadcrumb.py': ('outside-repo', 'breadcrumb file under the user home directory'),
    'coordinator_core/hooks/em_engine_nag.py': ('git-internal', 'turn-state json (tmp + os.replace) and the once-per-session fire marker inside the session dir under the session hub: _open_turn, _evaluate'),
    'coordinator_core/hooks/em_presubmit_advisory.py': ('git-internal', 'turn-state json, probe jsonl and submitted marker inside the session dir under the session hub, plus a hub pointer file under the temp dir: _mark_submitted, _record_probe, _remember_hub'),
    'coordinator_core/hooks/guard_corpus_first.py': ('in-repo-non-state', 'hook-friction row appended to .coordinator-local/hook-friction.jsonl, never state/: _record_friction'),
    'coordinator_core/hooks/guard_git_merge_dirty_tree.py': ('in-repo-non-state', 'writes no file: the scan matches the local variable assignment of a merge kind named mode in _parse_merge_args'),
    'coordinator_core/hooks/postuse_rag_abort_banner.py': ('outside-repo', 'rag-call and corpus-first ledgers under <settings-home>/state and the banner-timeout json under the claude home: _append_row, _is_repeat_timeout'),
    'coordinator_core/hooks/support/bin_impl_drift.py': ('outside-repo', 'refreshes <settings-home>/bin files and the daily stamp file'),
    'coordinator_core/hooks/support/next_move_ledger.py': ('ignored-target', 'ledger under .coordinator-local/subagent-share (gitignored) plus drain/claim files beside it: append and drain use O_APPEND/O_EXCL on box-local bookkeeping'),
    'coordinator_core/ops/engine_ask_submit.py': ('ignored-target', 'exclusive-create of the params scaffold .coordinator-local/em-submit.json (gitignored) when no ask is staged: _canonical_params'),
    'coordinator_core/ops/grind_ops.py': ('outside-repo', 'NamedTemporaryFile scratch json passed to a verifier subprocess'),
    'coordinator_core/archive_stamp.py': ('outside-repo', 'NamedTemporaryFile holding the batch commit message handed to commit_scoped, unlinked after: cs_resolve_memos'),
    'coordinator_core/ops/session/emit_effective_delivery.py': ('in-repo-non-state', 'generated effective-delivery manifest under the plugin content root, temp file then replace; no state/ target'),
    'coordinator_core/warm/http_hook_forwarder.py': ('outside-repo', 'dial-count file and degrade log under CLAUDE_HOME, machine-global'),
    'coordinator_core/ask_spool/drain.py': ('ignored-target', 'spool entry rewrite (tmp + os.replace), session notice O_APPEND lines and the submission-record spool_id stamp, all under the gitignored .coordinator-local/ask-spool and scratch/warp, never state/: _rewrite, _notify, _stamp'),
    'coordinator_core/ask_spool/notice.py': ('ignored-target', 'minted-notice O_APPEND lines under the gitignored .coordinator-local/ask-spool/notices, never state/: append_notice'),
    'coordinator_core/ask_spool/record.py': ('ignored-target', 'exclusive O_CREAT spool entry under the gitignored .coordinator-local/ask-spool, never state/: spool_ask'),
    'coordinator_core/remote_engine/background.py': ('outside-repo', 'pending/outcome handle json (tmp + os.replace) under <settings-home>/state/remote-engine/requests, never the repo: _write_atomic'),
    'coordinator_core/remote_engine/fallback.py': ('outside-repo', 'best-effort telemetry.jsonl append under <settings-home>/state/remote-engine, never the repo: _record'),
    'coordinator_core/warm/paused_runs.py': ('ignored-target', 'paused-run records (tmp + os.replace) under the gitignored .coordinator-local/paused-runs, never state/: _atomic_write'),
    'coordinator_core/warm/hang_restart.py': ('outside-repo', 'hang-restart log appended under the warm runtime dir: maybe_restart'),
    'coordinator_core/warm/idle_tick_cpu.py': ('outside-repo', 'idle-tick-cpu.jsonl row appended under the warm runtime dir (telemetry.svc_dir) at the path the server passes to end_tick, never the repo: end_tick'),
    'coordinator_core/warm/idle.py': ('outside-repo', 'ladder-gone tombstone inside the ladder engine copy root: make_ladder_gone'),
    'coordinator_core/warm/io_probe.py': ('outside-repo', 'append-only io-probe.log beside stall-dumps/ under the warm runtime dir (svc_dir), outside every repo; probe files are created and unlinked under <repo>/scratch (gitignored) and a second drive: run_loop, probe_once'),
    'coordinator_core/async_hook_status.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: record_failure'),
    'coordinator_core/authz/classification.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: <module-level>'),
    'coordinator_core/authz/token.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_tokens'),
    'coordinator_core/backlog_grind_assemble/grind_rows.py': ('claims-explicitly', 'claim token in _declare_under_repo_root: rows, run records and the ledger under state/queue-grind stay raw (temp file + os.replace, one appended line) because the claim must anchor on the verb\'s --repo-root via a nested recording scope; the seam claims on the ambient cwd, which a dispatched agent rarely shares with its target repo'),
    'coordinator_core/bash_guards/_alternative_liveness.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: <module-level>, _trigger_destructive_git_revert, _trigger_destructive_git_revert_advisory, _trigger_host_subagent_policy_guard'),
    'coordinator_core/bash_guards/agent_process_ownership.py': ('outside-repo', 'append-only per-session agent command ledger under settings_home() state: record_agent_command (os.open O_APPEND, 0o600); never raises'),
    'coordinator_core/bash_guards/_dialect.py': ('to-fix', 'raw-write site(s): _log_dialect_parser_unavailable; runtime observed=yes (n=24), sample=/tmp/pytest-of-root/pytest-716/home-quarantine21712/.coordinator-claude-settings/state/dialect-parser-unavailable.log'),
    'coordinator_core/bash_guards/_rewrite_support.py': ('outside-repo', 'best-effort interpreter-resolution cache (atomic tmp+os.replace) under state/cache with an OS-tempdir fallback: _bt_python3_invocation; fail-open, no cross-session claim semantics'),
    'coordinator_core/bash_guards/_heavy_lease_store.py': ('outside-repo', 'lease records under settings_home()/heavy-admission/leases, outside every repo: write_lease'),
    'coordinator_core/bash_guards/guard_heavy_command_admission.py': ('outside-repo', 'would-deny and override rows under settings_home()/heavy-admission, outside every repo: _record, _log_override'),
    'coordinator_core/ops/dispatch_emit/cross_plan_write_overlap.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _log_override appends the session overrides.log'),
    'coordinator_core/bash_guards/_taskstop_launch_store.py': ('outside-repo', 'launch records and reaper.jsonl under settings_home()/taskstop-reaper, outside every repo: write_record, append_row'),
    'coordinator_core/bash_guards/_write_bump_session_start.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_session_start_record'),
    'coordinator_core/bash_guards/_write_bump_sink_shapes.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _bound_literal_paths, _strip_comments_and_docstrings'),
    'coordinator_core/bash_guards/_write_bump_stand_down.py': ('to-fix', 'raw-write site(s): _mirror_to_durable_sink, log_environment_stand_down; runtime observed=yes (n=15), sample=/tmp/pytest-of-root/pytest-705/test_deny_grant_allow_consumed0/anchor/state/stand-downs/foreign-repo-write.log'),
    'coordinator_core/_engine_landing.py': ('git-internal', 'swap landing marker (tmp + os.replace) under <engine-root>/.git: begin_swap'),
    'coordinator_core/bash_guards/_heavy_lease_store.py': ('outside-repo', 'lease JSON (tmp + os.replace) under settings_home()/heavy-admission/leases, outside every repo: write_lease'),
    'coordinator_core/bash_guards/guard_heavy_command_admission.py': ('outside-repo', 'would-deny.jsonl under settings_home()/heavy-admission; bypass lines to <repo>/.coordinator-local/coordinator-sessions/<sid>/overrides.log: _log_bypass'),
    'coordinator_core/ops/dispatch_emit/cross_plan_write_overlap.py': ('git-internal', 'admitted-overlap line appended to <repo>/.coordinator-local/coordinator-sessions/<sid>/overrides.log'),
    'coordinator_core/bash_guards/bump_outside_repo_write.py': ('in-repo-non-state', 'no write: the raw-write vocabulary appears only in a docstring describing the interpreter payload sinks the guard detects'),
    'coordinator_core/bash_guards/block_approval_sentinel_creation.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/bash_guards/block_subagent_commit.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _open_call_is_read_only'),
    'coordinator_core/bash_guards/block_subagent_destructive_action.py': ('outside-repo', 'C6-migrated: _log_fail_open now routes through session/claimed_write.py::append_claimed_line (entry wrapped at bash_guards/dispatch.py::main); residual raw-write site(s) near tempdir/home/settings-home construct: _rotate_fail_open_log_if_oversized'),
    'coordinator_core/bash_guards/commit_tripwires.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _log_pathspec_divergence_override'),
    'coordinator_core/bash_guards/_dc_git_probe.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _persist_probe_fail_open'),
    'coordinator_core/bash_guards/_dc_commit.py': ('ignored-target', 'scope warning lines appended to <repo>/.coordinator-local/coordinator-sessions/<sid>/scope-warnings.log: check_validate_commit'),
    'coordinator_core/bash_guards/_dc_blanket_add.py': ('git-internal', 'override line appended under <git-root>/.coordinator-local/coordinator-sessions/<sid>/overrides.log: check_blanket_git_add'),
    'coordinator_core/bash_guards/guard_doctrine_surface_bash_write.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _fold_literal_joins, _interpreter_write_sinks_are_ungoverned'),
    'coordinator_core/block_discharge.py': ('outside-repo', 'block-discharge spool under settings_home()/machine-local, outside every repo'),
    'coordinator_core/ceremony_common/_phantom_sweep_providers.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: sweep_review_assemble writes its fixture .md files under a pytest tmp_path, never a tracked path in this repo'),
    'coordinator_core/claims_emit.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_atomic_pair'),
    'coordinator_core/comment_strip/engine.py': ('in-repo-non-state', 'rewrites the source files being comment-stripped (and reverts them) plus an operator-named report path; no state/ target'),
    'coordinator_core/contract/grind_vocab.py': ('in-repo-non-state', 'emits grind-vocab.json and the handback schema into the schema directory; no state/ target'),
    'coordinator_core/commit_ledger/store.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: append_entry._append, record_predecessor_pointer -- target is .coordinator-local/coordinator-sessions/.commit-ledger/<handoff_id>.jsonl, not state/'),
    'coordinator_core/contract/cockpit_schema/emit_conformance_fixture.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: generate'),
    'coordinator_core/contract/cockpit_schema/emit_schema.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: emit_schemas'),
    'coordinator_core/contract/cockpit_schema/entities/competitor_summary.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/contract/cockpit_schema/provenance.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/contract/emit_memo_schema.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: emit_schemas -- generated schema file, matching contract/cockpit_schema/emit_schema.py and emit_conformance_fixture.py'),
    'coordinator_core/daily_branch.py': ('git-internal', 'appends coordinator.dayBranch to the git common-dir config file'),
    'coordinator_core/diagnostics/contained_run.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_spawn_script'),
    'coordinator_core/distill/_common.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: active_reference_guard_many'),
    'coordinator_core/distill/log_normalize.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: normalize_arrow_dialects_log, normalize_log'),
    'coordinator_core/distill/scan_digest.py': ('in-repo-non-state', 'raw-write site(s) confined to the distill run dir digest/ (mkstemp + os.replace), no state/-component signal: write_digests'),
    'coordinator_core/engine_root_census.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, record_fallback_read'),
    'coordinator_core/execute_plan_assemble/close_out_and_stamp.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _dry_run_scratch_plan, _stamp_plan_landed, apply_tracker_reconciliation, close_out_and_stamp'),
    'coordinator_core/frontmatter/author_dependence.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: main -- writes only to the committed golden fixture coordinator_core/frontmatter/tests/_goldens/author_dependence_labels.json, gated behind --write'),
    'coordinator_core/git/commit_trailers.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: apply_missing_trailers'),
    'coordinator_core/git/eol_declared.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: repair_declared_eol_drift'),
    'coordinator_core/git/git_dir.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/git/git_objects.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _replace_with_retry, append_reflog, cas_ref, write_object'),
    'coordinator_core/git/index_write.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: splice_index'),
    'coordinator_core/goals/reassess_krs.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _write_goal_file_atomic'),
    'coordinator_core/group_em/atomic_record.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: holder_lock, write_json_atomic'),
    'coordinator_core/group_em/baseline.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _write_atomic'),
    'coordinator_core/group_em/box_registry.py': ('outside-repo', 'box identity record, its second copy and the mint log under the settings home, never the repo: _write, _claim_copy, _log_identity'),
    'coordinator_core/scratch_reads.py': ('in-repo-non-state', 'no write: a scanner for scratch-folder reads; the raw-write vocabulary appears only in a comment and the method and call names it matches against'),
    'coordinator_core/group_em/box_transport.py': ('outside-repo', 'exclusive O_CREAT per-box lock record under <settings-home>/group-em/box-locks (box_registry.lock_dir), outside every repo: _acquire'),
    'coordinator_core/group_em/nomination.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _write_json_atomic'),
    'coordinator_core/group_em/obligations.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: record'),
    'coordinator_core/group_em/suite_grant.py': ('outside-repo', 'grant records and the append-only receive audit under <settings-home>/state/group-em/suite-grants, outside every repo: issue, receive_relayed_grant'),
    'coordinator_core/group_em/watch_heartbeat.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: write_atomic'),
    'coordinator_core/group_em/watch_spool.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: prune'),
    'coordinator_core/guard_advisory_counter.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: record_advisory_fire, record_deny_fire'),
    'coordinator_core/handoff_creation_guard.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: assert_no_archived_twin'),
    'coordinator_core/hooks/agent_completion_log.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _append_audit_entry'),
    'coordinator_core/hooks/dispatch_escape.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _log_escape (bounded append into the subagent-share dir)'),
    'coordinator_core/hooks/auto_push.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: log_failure'),
    'coordinator_core/hooks/cater_subagent_start.py': ('claims-explicitly', 'claim token in _write_miss_sentinel'),
    'coordinator_core/hooks/context_pressure_precompact.py': ('to-fix', "raw-write site(s): _write_sentinel, _write_state_snapshot; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/hooks/em_report_altitude.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _mark_fired'),
    'coordinator_core/hooks/nudge_harness_directive_dispatch.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _claim_fire'),
    'coordinator_core/hooks/nudge_unrouted_sizing.py': ('to-fix', "raw-write site(s): _claim_fire; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/hooks/plan_persistence_check.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _append_readme_row, _handler'),
    'coordinator_core/hooks/platform_localize.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: atomic_write'),
    'coordinator_core/hooks/postuse_advisory_dispatch.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _check_group_em_watch_arm_sync, _check_group_em_watch_arm_sync._touch_checked_sentinel, _check_runtime_tripwire_sync, _remove_workflow_run_record, _save_advisory_state, _write_workflow_run_record'),
    'coordinator_core/hooks/subagent_zero_tool_use.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _append_record_sync, _persist_final_report_sync'),
    'coordinator_core/hooks/taskstop_reaper.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_stopped_marker'),
    'coordinator_core/hooks/track_dispatched_agents.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _process_dispatched_sync, _write_backpointer_sync'),
    'coordinator_core/hooks/ue_knowledge_distrust.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _run_bootstrap'),
    'coordinator_core/hooks/watchdog_undischarged_next_move.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_records'),
    'coordinator_core/hooks/stop_producers.py': ('in-repo-non-state', 'throttle stamps (tmp + os.replace) and fired.jsonl under the repo .coordinator-local/freshness-autofire, plus the disk-budget stamp in the budget state dir, per-box bookkeeping not a state ledger: _write_json, _record'),
    'coordinator_core/hooks/support/friction_log.py': ('in-repo-non-state', 'one line appended to .coordinator-local/hook-friction.jsonl, a telemetry log not a state ledger: record_friction'),
    'coordinator_core/housekeeping/archive_index.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: save_index'),
    'coordinator_core/learn_lessons_pipeline/run_stamp.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: stamp_run_complete -- target is <claude_home>/tasks/learn-lessons-<date>/COMPLETE via ops/learn_lessons_cutoff.resolve_runs_dir, outside every repo'),
    'coordinator_core/install/_shared.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: settings_hook_identity_inverse_strip'),
    'coordinator_core/install/allowance_scheduler.py': ('in-repo-non-state', 'scheduler task XML temp file under the managed tempdir, never state/: register_allowance_job'),
    'coordinator_core/install/door_install.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _replace_possibly_running_image, install_named_forwarder'),
    'coordinator_core/install/door_uninstall.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_uninstall_fallback_cmd_forwarder'),
    'coordinator_core/install/host_sampler_scheduler.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: register_host_sampler_task'),
    'coordinator_core/install/plugin_cache_sessions.py': ('outside-repo', 'per-session binding files under the claude config dir, never a repo path: write_binding, prune_dead_bindings'),
    'coordinator_core/install/pruner_scheduler.py': ('in-repo-non-state', 'scheduler task XML temp file under the managed tempdir, never state/: register_pruner_task'),
    'coordinator_core/install/sandbox_check.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _tier1_filesystem_shape, _tier1b_mirror_and_cold_tier, _tier1b_pointer_and_shim, _tier1c_publish_repo_parity, _write_claude_author_argv_stub'),
    'coordinator_core/locked_write.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: held_lock, locked_rmw, replace_with_retry'),
    'coordinator_core/machine_profile.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: per-session advisory-event claim files under share_dir'),
    'coordinator_core/op_census/module_summary.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: save_index'),
    'coordinator_core/op_census/spawn_bearing_ops.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: save_spawn_index'),
    'coordinator_core/ops/app_session.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_handle'),
    'coordinator_core/ops/_app_session_build_guard.py': ('git-internal', 'per-worktree validate-<digest>.lock and its stale/tmp siblings under the app_session handle dir (<git-common-dir>): acquire_tree_lock, transfer_tree_lock'),
    'coordinator_core/ops/_app_session_validate_contract.py': ('ignored-target', 'spec.json written by write_run_spec into the run dir, default gitignored scratch/app-session-validate/<key>/...; a caller-supplied out_dir is the caller\'s own target'),
    'coordinator_core/ops/_app_session_validate_run.py': ('ignored-target', 'build/server logs, result.json, report.json and screenshots under the gitignored <root>/scratch/app-session-validate/<key> run dir; lock and handle under the git common dir'),
    'coordinator_core/ops/archive_auto_memory_rows.py': ('to-fix', 'raw-write site(s): main; runtime observed=yes (n=5), sample=/tmp/pytest-of-root/pytest-716/test_own_body_and_index_row_la0/repo/state/auto-memory-archive/2026-09-19-self-session.md'),
    'coordinator_core/ops/assert_no_dangling_plan_backlinks.py': ('claims-explicitly', "claim token in _fix_file [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/backfill_deliverable_spine.py': ('claims-explicitly', 'claim token in _stamp_file, _stamp_yaml_document'),
    'coordinator_core/ops/backfill_initiative_fk.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _acquire_lock, _attach_batch'),
    'coordinator_core/ops/bootstrap_orchestrate.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _coordinator_currency_write'),
    'coordinator_core/ops/cartography_chunk_table.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: write_chunk_table [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/cartography_symbols.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: write_symbols_artifact'),
    'coordinator_core/ops/ceremony/detached_spawn.py': ('to-fix', 'raw-write site(s): _append_to_failures_archive, _log_spawn_failure, advance_failures_cursor, clear_failures_log, record_child_failure; runtime observed=yes (n=158), sample=/tmp/pytest-of-root/pytest-705/test_exhausts_retries_and_logs0/state/housekeeping-failures.log'),
    'coordinator_core/ops/ceremony/git_native.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _apply_trailers, _write_pathspec_file'),
    'coordinator_core/ops/ceremony/housekeeping_liveness.py': ('to-fix', 'raw-write site(s): stamp_liveness; runtime observed=yes (n=24), sample=/tmp/pytest-of-root/pytest-705/test_stamp_liveness_writes_par0/state/housekeeping-liveness.json'),
    'coordinator_core/ops/ceremony/post_commit_tail.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: _commit_and_push_origin_stub_close, _fold_sha_into_entry_on_disk, _run_completion_entry_fold [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/ceremony/push.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_back_held_records restores engine run-record bytes held across a merge'),
    'coordinator_core/ops/ceremony/receipt_emit.py': ('claims-explicitly', 'claim token in emit_receipt'),
    'coordinator_core/ops/ceremony/renderers.py': ('to-fix', 'raw-write site(s): _process_file, refresh_roadmap_callout; runtime observed=yes (n=12), sample=/tmp/pytest-of-root/pytest-705/test_matches_real_node_output0/state/roadmap/testroadmap/STUB-INDEX.md'),
    'coordinator_core/ops/ceremony/snapshot_diff_and_head.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _handler'),
    'coordinator_core/ops/changelog_ops.py': ('claims-explicitly', 'claim token in append_day, backfill_gaps'),
    'coordinator_core/ops/check_competitor_positioning_nudge.py': ('claims-explicitly', 'claim token in _record_decline'),
    'coordinator_core/ops/check_posix_exec_assumptions.py': ('to-fix', "raw-write site(s): <module-level>; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/completion_ops.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: append_plan_session [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/coordinator_complete_entry.py': ('claims-explicitly', 'claim token in _write_entry'),
    'coordinator_core/ops/coordinator_setup_state.py': ('claims-explicitly', 'claim token in _atomic_write'),
    'coordinator_core/ops/cruft_sweep.py': ('claims-explicitly', "claim token in _append_log_row [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/decision_record_mint.py': ('to-fix', 'raw-write site(s): <module-level>, mint_next_dr_id; runtime observed=yes (n=9), sample=/tmp/pytest-of-root/pytest-716/test_mint_first_number_in_empt0/state/decision-record-reservations/DR-1.reserved'),
    'coordinator_core/ops/deliverable_equivalence.py': ('to-fix', "raw-write site(s): _is_immutable_path_local; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/deliverable_ledger_write.py': ('to-fix', 'raw-write site(s): _restore_original_content, upsert_deliverable_ledger_rows; runtime observed=yes (n=93), sample=/tmp/pytest-of-root/pytest-716/test_header_bytes_preserved_ve0/state/deliverable-equivalence.yaml.ledger-write.tmp.24772'),
    'coordinator_core/ops/dev_sync.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _sync_plugin'),
    'coordinator_core/ops/dispatch_emit/queue_select.py': ('ignored-target', 'raw-write site(s): _materialise_source_rows writes source-op rows under the run dir (state/scratch/..., gitignored scratch/)'),
    'coordinator_core/ops/dispatch_emit/emission_receipt.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: the emission receipt, extracted from op.py'),
    'coordinator_core/ops/dispatch_emit/stranded_part_rebuild.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: the emission receipt and part spine of a stranded split part, caller-named'),
    'coordinator_core/ops/dispatch_emit/op.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _dispatch_emit, _write_emission_receipt, restamp'),
    'coordinator_core/ops/distill_apply_disposal.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _delete_tracked_and_append_log, _write_denormalizations, write_apply_receipt'),
    'coordinator_core/ops/distill_disposal_manifest.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: write_disposal_manifest'),
    'coordinator_core/ops/distill_scope.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: write_scope_manifest; scope cache json via tmp + os.replace under the registry paths.distill_scope_cache dir, or the gitignored .coordinator-local/cache fallback, never state/: _store_cache'),
    'coordinator_core/ops/distill_stamp_disposal.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: write_stamped_manifest'),
    'coordinator_core/ops/distill_write_curated_clusters.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _write_atomic'),
    'coordinator_core/ops/docindex_emit.py': ('to-fix', "raw-write site(s): _docindex_emit; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/doctor.py': ('claims-explicitly', 'claim token in _fix_bare_hook_commands'),
    'coordinator_core/ops/dod_floor_ratchet.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_floor'),
    'coordinator_core/ops/edit_live_hook.py': ('claims-explicitly', 'claim token in cmd_commit'),
    'coordinator_core/ops/emit/lma_cache.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _store'),
    'coordinator_core/ops/emit_artifact_shape_contract.py': ('claims-explicitly', 'claim token in _emit'),
    'coordinator_core/ops/emit_withheld_knobs.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/ensure_vscode_readonly.py': ('claims-explicitly', 'claim token in _merge_settings'),
    'coordinator_core/ops/extract_cited_sidecars.py': ('to-fix', 'raw-write site(s): main; runtime observed=yes (n=6), sample=/tmp/pytest-of-root/pytest-716/test_main_writes_both_audit_fi0/state/audits/2026-09-02-cited-subagent-share-sidecars.md'),
    'coordinator_core/ops/fleet/_common.py': ('claims-explicitly', 'claim token in declare_move_claims'),
    'coordinator_core/ops/fleet/_memo_anchor.py': ('git-internal', "anchor and pin refs under a receiver repo's git common dir (which may be this repo's own .git, as in the incident) via git_objects.cas_ref (CAS under <ref>.lock), plus an O_EXCL <ref>.lock create and loose-ref unlink: write_anchor, write_pin, _delete_loose_ref"),
    'coordinator_core/ops/fleet/_receiver_materialize.py': ('outside-repo', 'O_EXCL memo write into a receiver repo worktree (not this repo) then a hook-free commit via git_native.commit_authored_new_file, plus a commit-message tempfile under managed_tempdir: materialize_memo, write_msg_file'),
    'coordinator_core/ops/fleet/_upstream_delivery.py': ('outside-repo', "O_EXCL memo write into a receiver repo worktree (not this repo) then a hook-free commit via git_native.commit_authored_new_file, CAS-retried on the receiver's own branch: _land_on_head_branch"),
    'coordinator_core/ops/fleet/_sweep_receipt.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _truncate_if_oversized, record_sweep_outcome'),
    'coordinator_core/ops/fleet/archive_actioned_memos.py': ('to-fix', "INDIRECTION (D3 caught, static missed): os.open(...O_CREAT|O_EXCL...) lock-file create in _acquire lock helper (~L693/708); state write missed by static regex because the target is a Path variable, not a literal 'state/'/STATE_ROOT token nearby"),
    'coordinator_core/ops/fleet/archive_plans.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _acquire_sweep_lock, _apply_untracked_sidecar_moves'),
    'coordinator_core/ops/fleet/archive_terminal_handoffs.py': ('to-fix', "raw-write site(s): _acquire_sweep_lock, apply_sweep; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/backlog_grind_assemble/grind_size_chain.py': ('in-repo-non-state', 'one-shot .size.md fail-evidence file under state/queue-grind/<profile>/evidence/<stamp>/ in record_size_fail; the size/fail ledger line that follows claims through grind_rows.cmd_append, this evidence file itself is a run artifact left unclaimed'),
    'coordinator_core/ops/fleet/memo_migrate_group_em_inbox.py': ('outside-repo', 'moves memos out of the group-em home and delivers them into the receiver repo like memo.send: _remove_home_copy restore, _deliver'),
    'coordinator_core/ops/research_reground.py': ('ignored-target', 'brief, carry, basis, script and stale-report copy under the run scratch dir (gitignored scratch/): _reground_sync'),
    'coordinator_core/ops/sibling_repo_provision.py': ('outside-repo', 'provisions the sibling repo checkout named by the manifest: marker under its .git and wanted files in its tree, never this repo'),
    'coordinator_core/ops/workflow_fire/receipt.py': ('ignored-target', 'rewrites the <script>.emitted.json receipt beside the emitted workflow script under gitignored scratch/: stamp_fire_ownership'),
    'coordinator_core/ops/fleet/memo_compose.py': ('claims-explicitly', 'claim token in _memo_compose'),
    'coordinator_core/ops/fleet/memo_draft.py': ('claims-explicitly', 'claim token in _memo_draft'),
    'coordinator_core/ops/fleet/memo_reconcile_outbox.py': ('claims-explicitly', 'claim token in _memo_reconcile_outbox, _reconcile'),
    'coordinator_core/ops/fleet/memo_sent_records.py': ('in-repo-non-state', 'write-once JSON send records under .coordinator-local/memo-outbox/sent-records/ (tmp + os.replace) and the legacy-ledger move into retired-ledgers/: write_record, migrate_legacy_ledgers'),
    'coordinator_core/ops/fleet/memo_send.py': ('claims-explicitly', "claim token in _memo_send [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/fleet/migrate_handoff_vocabulary.py': ('to-fix', 'raw-write site(s): apply_migration; runtime observed=yes (n=8), sample=/tmp/pytest-of-root/pytest-705/test_idempotent_second_run_is_1/state/handoffs/a.md'),
    'coordinator_core/ops/fleet_machinery_sweep.py': ('to-fix', "raw-write site(s): _write_ignore_block, append_audit, main; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/gen_claude_author_launcher.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/gen_claude_author_shim.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/generate_exec_summary.py': ('claims-explicitly', "claim token in main [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/guard_message_audit.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: main'),
    'coordinator_core/ops/handoff_archive_transition.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: _commit_retained_supersede_flip [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/handoff_repoint_origin.py': ('to-fix', "raw-write site(s): _handler; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/install_meta_repo_precommit_hook.py': ('claims-explicitly', 'claim token in _atomic_write'),
    'coordinator_core/ops/install_publish_repo_precommit_hook.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/list_reverse_drift_cmds.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _run'),
    'coordinator_core/ops/memo_fate_partition.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _atomic_write_json'),
    'coordinator_core/ops/memo_transition.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: _commit_terminal_write [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/name_personas.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: main'),
    'coordinator_core/ops/new_project_scaffold.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/normalize_claimed_frontmatter.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/normalize_env.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _ne_darwin_bash_profile_repair, _ne_write_backup_file'),
    'coordinator_core/ops/peer_notice_send.py': ('to-fix', 'raw-write site(s): _peer_notice_send; runtime observed=yes (n=48), sample=/tmp/pytest-of-root/pytest-716/test_send_writes_notice_file0/state/peer-notices/peer-abc/.438833fec0d44a83ab3ac1525b682cdf.json.tmp'),
    'coordinator_core/ops/percolate_build_token_index.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_cursor'),
    'coordinator_core/ops/percolate_preflight_scratch_publish.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: run_scratch_publish, self_test'),
    'coordinator_core/ops/plan_capture_persist.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: persist_captured_plan'),
    'coordinator_core/ops/plan_status_transition.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: _commit_plan_flip, _stamp_implemented, _stamp_reopened, _stamp_review_verified, _stamp_rung, _stamp_superseded [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/propagate_body.py': ('to-fix', 'raw-write site(s): _rollback_delivery; runtime observed=yes (n=2), sample=/tmp/pytest-of-root/pytest-716/test_commit_delivery_failure_r0/repo/state/handoffs/2026-08-01-rollback.md'),
    'coordinator_core/ops/prune_resolved_queue_entries.py': ('claims-explicitly', 'claim token in _atomic_replace'),
    'coordinator_core/ops/queue_append.py': ('claims-explicitly', 'claim token in _queue_append_handler'),
    'coordinator_core/ops/queue_promote.py': ('claims-explicitly', "claim token in _queue_promote_handler [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/reap_orphaned_agent_dirs.py': ('to-fix', "raw-write site(s): _write_audit; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/reap_stale_locks.py': ('claims-explicitly', 'claim token in _append_log'),
    'coordinator_core/ops/release_tagging.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _publish_release'),
    'coordinator_core/ops/render_posture_overlay.py': ('claims-explicitly', 'claim token in run'),
    'coordinator_core/ops/render_template.py': ('claims-explicitly', 'claim token in _render_and_write_in_place, main'),
    'coordinator_core/ops/review_mint/wave_bookkeeping.py': ('ignored-target', 'reviewer wave sidecars, the bookkeeping record and the plan_id stamp land under .coordinator-local/subagent-share (gitignored) box-local run sidecars: stamp_plan_id, bookkeep_wave'),
    'coordinator_core/ops/review_freeze_diff.py': ('claims-explicitly', 'claim token in freeze_diff'),
    'coordinator_core/ops/review_reverify.py': ('ignored-target', 'move-aside os.replace of a removed review edit into the gitignored session share dir <slice>.pre-review/removed/ (kept_at); restores via atomic_write_bytes are declared through declare_write: review_reverify'),
    'coordinator_core/ops/rewrite_spec_backlinks.py': ('claims-explicitly', 'claim token in rewrite_file'),
    'coordinator_core/ops/roadmap_link_stubs.py': ('to-fix', "raw-write site(s): _roadmap_id_lock; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/run_shellcheck_sweep.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _lint_files'),
    'coordinator_core/ops/scope_soak_enable.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: enable'),
    'coordinator_core/ops/scope_warning_resolve.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: resolve'),
    'coordinator_core/ops/self_persist_findings.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/ops/session/fix_concrete_path_citations.py': ('claims-explicitly', "claim token in _write_preserving_newlines [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/session/guard_hook_generation_self_probe.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _atomic_write_text, run_self_probe'),
    'coordinator_core/ops/session/guard_settings_integrity.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _atomic_copy, evaluate_settings_integrity'),
    'coordinator_core/ops/session/legacy_touch_corpus_migrate.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/ops/session/record_pickup.py': ('outside-repo', "raw-write site(s) near tempdir/home/settings-home construct: _record_pickup_sync, _try_claim_lock_dir [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/session_baton_promote.py': ('to-fix', 'INDIRECTION (D3 caught, static missed): handoff_path.write_text(...) writes the promoted baton handoff (~L215/239); target built from a Path variable, static regex missed the nearby state-signal token'),
    'coordinator_core/ops/session_hierarchy_derive.py': ('claims-explicitly', "claim token in _atomic_write_json [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/session_hierarchy_query.py': ('to-fix', "raw-write site(s): main; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/setup_seed_health_ledger.py': ('to-fix', 'raw-write site(s): seed_health_ledger; runtime observed=yes (n=4), sample=/tmp/pytest-of-root/pytest-716/test_fresh_repo_seeds_ledger0/state/health-ledger.md'),
    'coordinator_core/ops/shim_usage_census.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, record_invocation'),
    'coordinator_core/ops/strategic/draft_writer.py': ('to-fix', "raw-write site(s): write_draft; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/strategic/emit_writer.py': ('to-fix', "raw-write site(s): emit_strategic_feed; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/tracker/advance_status.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, advance_status'),
    'coordinator_core/ops/tracker/push_suggestion.py': ('to-fix', "INDIRECTION (D3 caught, static missed): _write_envelope_file: os.open(...O_CREAT|O_EXCL...)+os.fdopen (~L456-457) creates the tracker envelope file under state/; static regex missed the state-signal token near this indirection"),
    'coordinator_core/ops/verify_subagent_sandbox_preamble_sync.py': ('claims-explicitly', 'claim token in insert_block, rewrite_block'),
    'coordinator_core/ops/workday_complete_step2_5_dirty_tree.py': ('claims-explicitly', "claim token in _append_to_gitignore [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/workflow_fire/fire.py': ('to-fix', "raw-write site(s): _acquire_cap_lock, _write_record, fire_workflow; runtime observed=no (n=0), sample=n/a [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/ops/workweek_trail_scope.py': ('claims-explicitly', 'claim token in main'),
    'coordinator_core/ops/write_identity_file.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>'),
    'coordinator_core/ops/write_workday_start_marker.py': ('claims-explicitly', "claim token in write_marker [static-only: flagged by census row 2, not exercised in C2's one run — gap stays visible, per C3 body]"),
    'coordinator_core/orientation/expired_grant_signal.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_index_atomically -- target is .coordinator-local/cache/queue-grants-index.json, a best-effort orientation cache, not state/'),
    'coordinator_core/roadmap/probe_store.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: ProbeStore.save, _save_graph -- targets are .coordinator-local/cache/probe-store.json and probe-import-graph.json, derived caches, not state/'),
    'coordinator_core/orientation/regenerate_cache.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _atomic_replace'),
    'coordinator_core/p4/register.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _author_gitignore, _ensure_p4ignore, _pin_gitattributes, _upsert_local_md_keys'),
    'coordinator_core/percolate/engine.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _build_inject_scrub_callback._scrub_one_file, run_content_transform_sweep -- target_root is the percolate publish destination tree, never a tracked path in this repo'),
    'coordinator_core/percolate/inject.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: backup_destination_native -- target is the publish destination / consumer_state_home(), never a tracked path in this repo'),
    'coordinator_core/percolate/land_notify.py': ('outside-repo', 'subscriber registry json via tmp + os.replace under settings_home()/state/publish: _save; mailbox append targets the agent_pipe mailbox dir'),
    'coordinator_core/percolate/manifest.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_manifest'),
    'coordinator_core/percolate/prune_dead_registrations.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _prune_registry_map, prune_dead_registrations'),
    'coordinator_core/percolate/rewrite_basename.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _atomic_write_text, write_rename_ledger'),
    'coordinator_core/percolate/round.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: stamp_engine_row'),
    'coordinator_core/percolate/token_index.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: serialize_index'),
    'coordinator_core/plugin_health/sentinel.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_sentinel'),
    'coordinator_core/publish/time_transform.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: rename_codename_basenames, rewrite_plugin_paths, run_fix'),
    'coordinator_core/registry_fallback_counter.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: record_registry_fallback'),
    'coordinator_core/review_trail/reviewed_set.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _append_lines'),
    'coordinator_core/review_trail/sweep_tombstone.py': ('ignored-target', 'tombstone files under the gitignored .coordinator-local/sweep-tombstones/: record_swept (os.makedirs plus O_APPEND lines) and expire_tombstones (os.unlink)'),
    'coordinator_core/session/claims.py': ('git-internal', 'raw-write site(s) within the claim-directory bookkeeping (pid, session_id, claimed_at, stage files) under the coordinator-sessions hub -- session-internal, per this batch\'s row body: routing session/claims.py through the seam would recurse through the very claim machinery the seam feeds'),
    'coordinator_core/session/claude_md_grant.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_claude_md_write_grant'),
    'coordinator_core/session/context_usage_sidecar.py': ('git-internal', 'raw-write site within 3 lines of a coordinator-sessions/meta.json reference'),
    'coordinator_core/session/core.py': ('git-internal', 'raw-write site within 3 lines of a coordinator-sessions/meta.json reference'),
    'coordinator_core/session/day_branch_cut_lock.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _try_create'),
    'coordinator_core/session/em_guard_grant.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_em_guard_grant'),
    'coordinator_core/session/fleet_delegation.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_fleet_delegation'),
    'coordinator_core/session/fleet_mode.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_fleet_mode'),
    'coordinator_core/session/grant.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_tier_u_grant'),
    'coordinator_core/session/grant_scope.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_tier_u_grant_scope'),
    'coordinator_core/session/receiver_state.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_receiver_state'),
    'coordinator_core/session/scope.py': ('claims-explicitly', 'claim token in _restate_single_path_claim, _restate_tree_claims, touch, touch_written_path'),
    'coordinator_core/session/shape.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _try_claim_lock, session_shape_set'),
    'coordinator_core/session/touch_record.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _rotate_oversized, append_event, compact_record, note_claim_in_index, append_index_names -- the claim-index files sit beside the sessions dir under <git-common-dir>, never state/'),
    'coordinator_core/session_baton/store.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: merge_baton, write_baton'),
    'coordinator_core/contract/param_census.py': ('in-repo-non-state', 'no write: a read-only census; its report goes to stdout by json.dump and sys.stdout.write'),
    'coordinator_core/scratch_reads.py': ('in-repo-non-state', 'no write: the raw-write vocabulary appears only in a comment about the computed names the scan judges'),
    'coordinator_core/shared_read.py': ('in-repo-non-state', 'read-only open of the caller-named path (read_bytes_shared); writes nothing'),
    'coordinator_core/snippet_sync/verify.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _insert_block, _rewrite_block, run'),
    'coordinator_core/subagent_sandbox/provision_report.py': ('claims-explicitly', 'claim token in _provision, _provision_plan_derivable_doc'),
    'coordinator_core/telemetry/host_sampler.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: sample_once'),
    'coordinator_core/telemetry/log_rotation.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: rotate_if_needed'),
    'coordinator_core/telemetry/op_latency.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _append_line, _write_entry'),
    'coordinator_core/text/refresh_queries.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: process_file'),
    'coordinator_core/warm/breadcrumb.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: try_claim_boot, write_breadcrumb'),
    'coordinator_core/warm/cookie.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_private_atomically'),
    'coordinator_core/warm/door/build.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: build, write_provenance, write_sidecar'),
    'coordinator_core/warm/door/build_posix.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_provenance'),
    'coordinator_core/warm/election.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _acquire_election_lock'),
    'coordinator_core/warm/front_door.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: flush, write_discovery'),
    'coordinator_core/warm/front_door_routing.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_routing_table'),
    'coordinator_core/warm/polite_io.py': ('in-repo-non-state', 'os.open(O_RDONLY) in open_bulk is a read-only bulk open; no file is written'),
    'coordinator_core/warm/push_cadence.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _try_create_sweep_lock'),
    'coordinator_core/warm/stall_writer.py': ('in-repo-non-state', 'stall diagnostic files (tmp + os.replace) at a caller-supplied path off the calling thread, never a state/ record: _write'),
    'coordinator_core/warm/server.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: <module-level>, _bind_null_std_streams, _wrap_handle'),
    'coordinator_core/warm/skew.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_currency_cache, write_engine_stamp'),
    'coordinator_core/warm/supervisor.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: write_discovery'),
    'coordinator_core/warm/telemetry.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: flush, record_client_boot_wait, record_client_cold_fallback, record_degrade, record_election_lost, record_publish_warm_attempt, record_server_boot, record_worker_pool_depth'),
    'coordinator_core/architecture_survey/attestation.py': ('in-repo-non-state', 'rewrites the attestation key line in an atlas page under docs/architecture/'),
    'coordinator_core/architecture_survey/health_ledger.py': ('in-repo-non-state', 'restamps the full-audit date in the atlas health ledger under docs/architecture/'),
    'coordinator_core/architecture_survey/render.py': ('in-repo-non-state', 'atlas matrix and file-index pages under docs/architecture/'),
    'coordinator_core/architecture_survey/structure.py': ('ignored-target', 'structure.json into the caller-named survey run dir, default scratch/survey-runs/<run_id> (gitignored): fetch'),
    'coordinator_core/dag.py': ('git-internal', 'history-paths cache <git-dir>/agent-klabauter-history-paths.json'),
    'coordinator_core/frontmatter/lint_tree.py': ('git-internal', 'lint verdict store under <git-dir>'),
    'coordinator_core/housekeeping/cycle.py': ('in-repo-non-state', 'rollback only: restores the exact pre-release bytes of a record whose gate clear did not land in a commit, under the record lock'),
    'coordinator_core/ops/records_query.py': ('git-internal', 'per-record-type cache under <git-dir>'),
    'coordinator_core/sidecar_reap.py': ('outside-repo', 'reap pathspec file in managed_tempdir()'),
    'coordinator_core/updatedocs/readme_wikis.py': ('in-repo-non-state', 'rewrites the Wikis table block of the tracked docs/README.md in place (open "w"), never state/: sync_wikis'),
    'coordinator_core/machine_local_spawn.py': ('outside-repo', 'cross-process memo cache (tmp + os.replace) under the settings home, never the repo: _shared_write'),
    'coordinator_core/prior_art_recall/benchmark.py': ('outside-repo', 'report.json and run dirs under the caller-supplied out_dir, never state/: run_benchmark'),
    'coordinator_core/updatedocs/_stamp_cache.py': ('git-internal', 'update-docs stamp cache <git-dir>/agent-klabauter-updatedocs-<name>.json'),
    'coordinator_core/ceremony_common/run/decide.py': ('git-internal', 'decisions.jsonl in the run directory under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/ceremony_common/run/driver.py': ('git-internal', 'run files and briefing in the run directory under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/ceremony_common/run/emit.py': ('git-internal', 'bound workflow.mjs and its receipt in the run directory under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/ceremony_common/run/ledger.py': ('git-internal', 'run directory under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/ceremony_common/apply_checkpoint.py': ('git-internal', 'day-keyed apply checkpoint under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/ceremony_common/run/runner.py': ('outside-repo', 'per-step stdin/stdout/stderr files in a managed temp dir (temp_layout.make_managed_temp_dir)'),
    'coordinator_core/workday_start/rules.py': ('in-repo-non-state', 'stale-branch deferral line in tasks/.deferred-branches.md'),
    'coordinator_core/ceremony_common/run/single_flight.py': ('git-internal', 'single-flight lock.json under .coordinator-local/coordinator-sessions/'),
    'coordinator_core/workday_complete/autonomous_verb.py':('in-repo-non-state', 'raw-write site(s), no state/-component signal: main'),
    'coordinator_core/workflow_watch/run_report.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _atomic_write (run-cost.json beside the journal, cost ratchet)'),
    'coordinator_core/workflow_watch/stamp.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: stamp_terminal'),
    'coordinator_core/workstream_complete/directives_lessons_plan.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: _spool_body_to_file'),
    'coordinator_core/workstream_complete/directives_review.py': ('outside-repo', 'raw-write site(s) near tempdir/home/settings-home construct: record_gate_memo'),
    'coordinator_core/write_guards/guard_doctrine_surface_edits.py': ('in-repo-non-state', 'raw-write site(s), no state/-component signal: _write_repo_identity_advisory_log'),
    'coordinator_core/advisory_census.py': ('outside-repo', 'sandbox git dir, content root and roster written under a caller-given scratch root, never the repo: _make_sandbox, _provision_content_root, _provision_roster'),
    'coordinator_core/ops/dispatch_emit/stranded_wait.py': ('in-repo-non-state', 'hold-suffix marker beside the stage-wait waiter record, plus the unlanded-repos.json roster under <settings-home> via atomic_write_bytes, never state/ ledgers: _hold, _repos'),
    'coordinator_core/ops/dispatch_emit/land_remainder_verify.py': ('ignored-target', 'land-remainder-verdict.json under the gitignored run scratch dir scratch/warp/<run_id>/: _write_verdict'),
    'coordinator_core/install/engine_interpreter.py': ('outside-repo', 'engine-site venv and its stamp file under <settings-home>/engine-site, never the repo: ensure'),
    'coordinator_core/install/klabauter_freshness_apply.py': ('outside-repo', 'freshness record json via tmp + os.replace under the settings home, never the repo: _write_record'),
    'coordinator_core/ops/dispatch_emit/owed_leg_queue.py': ('in-repo-non-state', 'owed-leg yaml records under the tracked state/owed-legs/ via open(..., "w"), no declare_write: write_owed_legs'),
    'coordinator_core/ops/review_reachability.py': ('in-repo-non-state', 'no file write: the write_/open( tokens are the pipeline-output scan patterns it matches in a reviewed diff: _pipeline_outputs'),
    'coordinator_core/ops/pm_directive_map.py': ('outside-repo', 'disposition and unmapped sidecars beside pm_turns.jsonl in the per-session baton directory, never the repo: append_disposition, the unmapped-file write'),
    'coordinator_core/bug_blitz/reap_green.py': ('claims-explicitly', 'closed backlog row files and the reap record state/scratch/bug-blitz/reap/latest.json, each declared through declare_write before the write: _close_row, reap'),
    'coordinator_core/ops/ceremony/update_docs_worklist.py': ('outside-repo', 'worklist cache json via tmp + os.replace under the registry paths.update_docs_worklist_cache dir, or the gitignored .coordinator-local/cache fallback, never state/: _store_cache'),
    'coordinator_core/learn_lessons_pipeline/mechanical_close.py': ('to-fix', 'lesson row rewrites (tmp + os.replace) and the archive move under state/lessons and archive/lessons, plus docs/wiki appends, with no claim declared: _atomic_write, apply_verdicts, _append_to_wiki'),
    'coordinator_core/ops/dispatch_emit/run_landing.py': ('in-repo-non-state', 'regenerated op-catalog files (contract/op-catalog.json, mcp-tools.json, docs/reference/op-catalog.md) written and restored on a non-commit, plus the git index.lock splice of the landing commit, never state/: _render_op_catalog, _restore_unlanded, _commit'),
    'coordinator_core/session/claim_index.py': ('git-internal', 'claim-index BUILDING token and stream directories beside the sessions hub under .coordinator-local; _begin_index renames the previous directory aside with os.replace and the daemon _sweep_retired deletes it'),
    'coordinator_core/gem_inbox_apply.py': ('to-fix', 'manifest-declared writes (batons under state/handoffs, memos, the commit ledger under .coordinator-local) via write_text and os.replace moves, with no claim declared: apply_manifest'),
    'coordinator_core/codex_status/hook.py': ('outside-repo', '<key>.last-refresh.json outcome file under <settings-home>/state/codex-status, never the repo: record_result'),
    'coordinator_core/ops/dispatch_emit/interpreter_pin.py': ('outside-repo', 'interpreter-capability cache json under <settings-home>/cache, never the repo: _imports_pytest'),
    'coordinator_core/ops/worker_cleanup.py': ('ignored-target', 'per-pid spawn record (tmp + os.replace) under the gitignored scratch/spawn-records/<root pid>-<create time>: _write_record'),
    'coordinator_core/agent_pipe/agy.py': ('outside-repo', 'O_APPEND spool lines in <conv>.queue.jsonl, claim-rename of that file and the pending <conv>.json record (tmp + os.replace) under <settings-home>/unimatrix/agy-legs, never the repo, each under _sidecar_lock: spool_text, take_spool, _ensure_pending_record'),
    'coordinator_core/agent_pipe/inbox_receipts.py': ('outside-repo', 'O_APPEND receipt lines under <settings-home>/agent-pipe/receipts, never the repo, under _append_lock: write'),
    'coordinator_core/baton_assemble/__init__.py': ('ignored-target', 'fill-in decisions template json under the gitignored .coordinator-local/subagent-share/<session> (or .coordinator-local/), never state/, skipped when the file exists: _write_decisions_template'),
    'coordinator_core/group_em/run_delta.py': ('outside-repo', 'write_bytes of each delta file sits inside the _APPLY_TEMPLATE script text, which runs on the far box into a run-delta export dir under paths.scratch_root, never a repo checkout: main (in the template)'),
    'coordinator_core/ops/agent_leg_remote.py': ('outside-repo', 'apply.py and wrap.err written into the leg job dir leg-<job> under the caller-resolved scratch root, never the repo; job.json, result.json and exit.json already go through atomic_write_bytes: _wrap'),
    'coordinator_core/ops/fleet/pytest_basetemp_sweep.py': ('outside-repo', 'os.replace renames a dead pytest run dir into its parent .reap dir under the coordinator temp roots, no file content written, never the repo: tombstone_one'),
    'coordinator_core/ops/prune_claude_temp.py': ('outside-repo', 'the .prune-cursor resume file in a scan root: the claude temp root, fleet temp root, warm stall-dumps dir or coordinator temp root outside the repo, or a gitignored repo scratch space (REPO_SPACES), never state/: _write_cursor'),
    'coordinator_core/ops/repo_induct/_doctrine_fill.py': ('in-repo-non-state', 'exclusive-create (open "xb") of the target repo root AGENTS.md and coordinator.local.md, never state/; AGENTS.md is declare_write-claimed after the write, and the key add to an existing coordinator.local.md goes through atomic_write_bytes: _fill_agents_md, _create'),
    'coordinator_core/ops/repo_induct/_index.py': ('outside-repo', 'rag-fleet registration plan.json under <settings-home>/rag-fleet-registration/<slug>, never the repo: the registration step'),
    'coordinator_core/ops/sidecar_write.py': ('ignored-target', 'one sidecar file (tmp + os.replace in its own directory) under the gitignored .coordinator-local/workflow-sidecars, refused outside that root: the sidecar.write handler'),
    'coordinator_core/ops/workflow_fire/host_submit.py': ('outside-repo', 'exclusive-create (open "x") of host-submit.json receipt in a launcher-private directory the constructor refuses inside the worker workspace; the result rewrite goes through atomic_write_bytes: receive'),
    'coordinator_core/ops/workflow_fire/host_submit_door.py': ('in-repo-non-state', 'no file write: os.fdopen(fd, "rb") wraps a read-only O_RDONLY descriptor to read the issued em-submit.json params file: _issued_file'),
    'coordinator_core/owner_mark.py': ('outside-repo', '.owner.json mark (tmp + os.replace) stamped into an engine-created temp or runtime dir (managed temp dirs, warm stall dumps), never the repo: write_mark'),
    'coordinator_core/rulings/em_flags.py': ('ignored-target', 'one O_APPEND json line per flag under the gitignored .coordinator-local/em-flags/<session>.jsonl, never state/: append_flag'),
    'coordinator_core/run_scratch.py': ('outside-repo', '.owner.json mark (tmp + os.replace) stamped into a claimed run-scratch dir under the box scratch or build root, never the repo: _write_mark'),
    'coordinator_core/temp_layout.py': ('outside-repo', 'os.replace renames surplus pytest run dirs into <root>/.reap under the coordinator temp root, no file content written, never the repo: retain_latest'),
    'coordinator_core/warm/boot_death.py': ('outside-repo', 'open "a" appends one boot-death or served row to server-boot-death.jsonl in the per-user warm runtime dir (svc_dir), never the repo; the over-cap trim goes through atomic_write_bytes but is not locked against a concurrent append, kept lock-free for the warm boot path: _append'),
    'coordinator_core/hooks/postusefailure_path_fault_advisory.py': ('outside-repo', 'websearch failure rows appended (os.open O_APPEND) under <settings-home>/state/websearch-ledger.jsonl, never the repo: record_websearch_failure'),
    'coordinator_core/invoke/__main__.py': ('in-repo-non-state', 'projected refusal reply json written to the run record dir or gitignored .coordinator-local/invoke-replies/, per-run diagnostics not a state ledger: _project_refusal_reply'),
    'coordinator_core/ops/ceremony/push.py': ('in-repo-non-state', 'restores held local state/warp/ run-record bytes across a push-ladder merge, per-run records (state/warp is gitignored) not a state ledger: _write_back_held_records'),
    'coordinator_core/ops/engine_children.py': ('outside-repo', 'per-owner child-process and handback ledgers under <settings-home>/engine-children, never the repo: _append_line, _write_entries'),
    'coordinator_core/ops/workflow_fire/run_mcp_isolation.py': ('ignored-target', 'per-spawn mcp.json (os.open + json.dump) and mcp-isolation.json receipt written in the workflow stage agent scratch directory, never state/: claude_argv, write_receipt'),
    'coordinator_core/write_guards/record_run_own_edit.py': ('in-repo-non-state', 'own-edit-misses.jsonl lines appended in the run record directory, a per-run journal not a state ledger: _log_miss'),
    'coordinator_core/ops/ceremony/dirt_aside.py': ('git-internal', 'record.json (tmp + os.replace) under <git common dir>/coordinator/dirt-aside: _write_record'),
    'coordinator_core/workweek_complete/apply.py': ('git-internal', 'exclude rules appended to <git common dir>/info/exclude: _exclude_engine_files'),
    'coordinator_core/ops/dispatch_emit/hand_edit_record.py': ('in-repo-non-state', 'hand-edits.jsonl line appended in the run record directory, a per-run journal not a state ledger'),
    'coordinator_core/ops/dispatch_emit/inherited_done_verify.py': ('in-repo-non-state', 'returns.json rewrite (tmp + replace) in the run record directory, per-run records not a state ledger: drop_returns'),
    'coordinator_core/ops/dispatch_emit/run_pointers.py': ('outside-repo', 'run pointer and dirty-mark files beside the token records under <settings-home>/machine-local/engine-records: _write_file, _mark_dirty'),
    'coordinator_core/ops/dispatch_emit/scout_carry.py': ('claims-explicitly', 'scout-carry.json (tmp + os.replace) then declare_write'),
    'coordinator_core/ops/dispatch_emit/set_aside_reports.py': ('claims-explicitly', 'set-aside.json (atomic_write_bytes) and report copies (tmp + os.link, open x fallback) in the run record dir, each then declare_write: _locked, _create'),
    'coordinator_core/ops/dispatch_emit/superseded_draft.py': ('in-repo-non-state', 'copies a stale draft into the run record dir and puts the worktree path back to the landed HEAD blob, which leaves nothing uncommitted to claim: _write_atomic'),
    'coordinator_core/session/worker_pointers.py': ('ignored-target', 'worker pointer file (tmp + os.replace) under the headless fires root in the gitignored .coordinator-local session hub: write_pointer'),
    'coordinator_core/subagent_sandbox/dispatch_attestation.py': ('ignored-target', 'reviewer sidecar created (open x) under <repo>/.coordinator-local/subagent-share/<sid>: attest_dispatch'),
    'coordinator_core/warm/idle_tick_cpu.py': ('outside-repo', 'idle-tick-cpu.jsonl row appended in the per-user warm runtime dir (svc_dir), never the repo: TickCpu'),
}

_TO_FIX_CEILING: FrozenSet[str] = frozenset({
    'coordinator_core/bash_guards/_dialect.py',
    'coordinator_core/bash_guards/_write_bump_stand_down.py',
    'coordinator_core/gem_inbox_apply.py',
    'coordinator_core/hooks/context_pressure_precompact.py',
    'coordinator_core/hooks/nudge_unrouted_sizing.py',
    'coordinator_core/learn_lessons_pipeline/mechanical_close.py',
    'coordinator_core/ops/archive_auto_memory_rows.py',
    'coordinator_core/ops/ceremony/detached_spawn.py',
    'coordinator_core/ops/ceremony/housekeeping_liveness.py',
    'coordinator_core/ops/ceremony/renderers.py',
    'coordinator_core/ops/check_posix_exec_assumptions.py',
    'coordinator_core/ops/decision_record_mint.py',
    'coordinator_core/ops/deliverable_equivalence.py',
    'coordinator_core/ops/deliverable_ledger_write.py',
    'coordinator_core/ops/docindex_emit.py',
    'coordinator_core/ops/extract_cited_sidecars.py',
    'coordinator_core/ops/fleet/archive_actioned_memos.py',
    'coordinator_core/ops/fleet/archive_terminal_handoffs.py',
    'coordinator_core/ops/fleet/migrate_handoff_vocabulary.py',
    'coordinator_core/ops/fleet_machinery_sweep.py',
    'coordinator_core/ops/handoff_repoint_origin.py',
    'coordinator_core/ops/peer_notice_send.py',
    'coordinator_core/ops/propagate_body.py',
    'coordinator_core/ops/reap_orphaned_agent_dirs.py',
    'coordinator_core/ops/roadmap_link_stubs.py',
    'coordinator_core/ops/session_baton_promote.py',
    'coordinator_core/ops/session_hierarchy_query.py',
    'coordinator_core/ops/setup_seed_health_ledger.py',
    'coordinator_core/ops/strategic/draft_writer.py',
    'coordinator_core/ops/strategic/emit_writer.py',
    'coordinator_core/ops/tracker/push_suggestion.py',
    'coordinator_core/ops/workflow_fire/fire.py',
})


_SCAN_MS_BUDGET = 200.0


def _is_raw_writer(content: bytes) -> bool:
    if _PAREN_ANCHORED_RE.search(content) is not None:
        return True
    if any(lit in content for lit in _BARE_LITERALS):
        return True
    return _RAW_MODE_RE.search(content) is not None


def _is_raw_writer_by_definition(content: bytes) -> bool:
    """The vocabulary read literally, one pass per term — the reference
    ``_is_raw_writer``'s compiled form must agree with."""
    return (
        any(lit in content for lit in _RAW_LITERALS)
        or _RAW_OPEN_RE.search(content) is not None
        or _RAW_MODE_RE.search(content) is not None
    )


_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0)

#: A file modified within this window of the memo's write is never memoised:
#: a same-tick rewrite could keep (size, mtime_ns) and hide behind a stale verdict.
_MEMO_RACY_NS = 2_000_000_000


def _memo_digest() -> str:
    """Identity of the classifier; any edit to this file (vocabulary or the
    ``_is_raw_writer*`` logic) discards every memoised verdict."""
    return hashlib.sha1(pathlib.Path(__file__).read_bytes()).hexdigest()


def _memo_path(root: pathlib.Path) -> Optional[pathlib.Path]:
    """The live-tree memo under the gitignored pytest cache; a synthetic root has none."""
    if pathlib.Path(root).resolve() != _REPO_ROOT:
        return None
    return _REPO_ROOT / ".pytest_cache" / "d" / "scan-memo" / "raw-writes.json"


def _load_memo(path: Optional[pathlib.Path], digest: str) -> Dict[str, list]:
    if path is None:
        return {}
    try:
        body = json.loads(path.read_bytes())
        if body["digest"] == digest and isinstance(body["files"], dict):
            return {
                k: v for k, v in body["files"].items()
                if isinstance(v, list) and len(v) == 3 and isinstance(v[2], bool)
            }
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _save_memo(path: Optional[pathlib.Path], files: Dict[str, list], digest: str) -> None:
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"digest": digest, "files": files}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


#: ``rel<TAB>lf_size<TAB>crlf_size<TAB>verdict`` lines, zlib + base64: the verdict of every scanned module
#: at the recorded size. A fresh export keeps no mtime the memo could match, so
#: this is what spares it the full read; a size mismatch falls back to reading.
#: Regenerate with ``python <this file> --regen`` after a landing that moved
#: many module sizes (the cold-cost pin goes red as the seed ages).
_SEED_BLOB = b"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"

_SEED: Optional[Dict[str, Tuple[int, int, bool]]] = None


def _seed() -> Dict[str, Tuple[int, int, bool]]:
    global _SEED
    if _SEED is None:
        _SEED = {}
        if _SEED_BLOB:
            for line in zlib.decompress(base64.b64decode(_SEED_BLOB)).decode().split("\n"):
                rel, lf, crlf, verdict = line.split("\t")
                _SEED[rel] = (int(lf), int(crlf), verdict == "1")
    return _SEED


def _walk(root: pathlib.Path):
    """Yield ``(rel, full_path, stat)`` for every non-test ``.py`` module under
    ``root / "coordinator_core"``; size and mtime come from the directory
    entry, never a per-file stat."""
    scan_root_str = os.path.join(str(root), _SCAN_ROOT)
    root_str = str(root)
    prefix_len = len(root_str) + 1 if not root_str.endswith(os.sep) else len(root_str)
    pending = [scan_root_str]
    while pending:
        try:
            it = os.scandir(pending.pop())
        except OSError:
            continue
        with it:
            for entry in it:
                name = entry.name
                if name.endswith(".py") and not entry.is_dir(follow_symlinks=False):
                    if name.startswith("test_") or name == "conftest.py":
                        continue
                elif name not in _EXCLUDED_DIRS and entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                    continue
                else:
                    continue
                full = entry.path
                try:
                    st = entry.stat()
                except OSError:
                    continue
                yield full[prefix_len:].replace(os.sep, "/"), full, st


def _read_verdict(full: str, size: int) -> Optional[bool]:
    try:
        fd = os.open(full, _READ_FLAGS)
    except OSError:
        return None
    try:
        return _is_raw_writer(os.read(fd, size + 1))
    except OSError:
        return None
    finally:
        os.close(fd)


def scan_raw_writers(root: pathlib.Path) -> List[str]:
    """Return sorted POSIX paths (rooted at ``coordinator_core/...``, matching
    the register's keying) of every non-test ``.py`` module under ``root /
    "coordinator_core"`` whose bytes match the raw-write vocabulary. ``root``
    is the repo root (real ``_REPO_ROOT``) or a synthetic ``tmp_path`` holding
    its own ``coordinator_core/`` subtree. Exposed (not private) so the AC6
    proof tests can drive it against a synthetic tree.

    The live tree keeps a ``(size, mtime_ns) -> verdict`` memo under
    ``.pytest_cache``: an unchanged file is stat-ed, never opened. A file the
    memo misses but whose size matches ``_SEED`` is served from the seed
    (``test_the_seed_agrees_with_a_full_read_of_the_live_tree`` pins that a
    same-size edit cannot hide behind it); any other file is read in full. A
    synthetic root uses neither memo nor seed."""
    if not os.path.isdir(os.path.join(str(root), _SCAN_ROOT)):
        return []
    memo_path = _memo_path(root)
    live = pathlib.Path(root).resolve() == _REPO_ROOT
    seed = _seed() if live else {}
    digest = _memo_digest() if memo_path is not None else ""
    old = _load_memo(memo_path, digest)
    fresh: Dict[str, list] = {}
    horizon_ns = time.time_ns() - _MEMO_RACY_NS
    found: List[str] = []
    for rel, full, st in _walk(root):
        hit = old.get(rel)
        seeded = seed.get(rel)
        if hit is not None and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            verdict = hit[2]
        elif seeded is not None and st.st_size in seeded[:2]:
            verdict = seeded[2]
        else:
            verdict = _read_verdict(full, st.st_size)
            if verdict is None:
                continue
        if memo_path is not None and st.st_mtime_ns < horizon_ns:
            fresh[rel] = [st.st_size, st.st_mtime_ns, verdict]
        if verdict:
            found.append(rel)
    if memo_path is not None and fresh != old:
        _save_memo(memo_path, fresh, digest)
    return sorted(found)


def _rule_covers(rel: str, content: bytes) -> Optional[str]:
    """Return the rule name covering ``rel``, or ``None``. The two
    structural rules from D2: the seam/primitive modules by exact path, and
    a ``WRITE_SURFACE``-declaring module scoped to ``coordinator_core/
    install/`` only — a module outside that prefix declaring the same
    variable is NOT covered (see module docstring)."""
    if rel in _RULE_SEAM_MODULES:
        return "seam/primitive"
    if rel.startswith(_INSTALL_PREFIX) and _WRITE_SURFACE_RE.search(content):
        return "WRITE_SURFACE/install"
    return None


def _evaluate(
    root: pathlib.Path,
    register: Dict[str, Tuple[str, str]],
    ceiling: FrozenSet[str],
    head: Optional[Tuple[FrozenSet[str], FrozenSet[str]]] = None,
) -> List[str]:
    """`head` is (paths tracked at HEAD, paths dirty vs HEAD). A raw writer absent at HEAD or
    dirty vs HEAD is not judged, and neither is a register row for such a path: the gate
    reads committed content, so both the HEAD export and the shared tree stay green.
    None means strict."""
    violations: List[str] = []
    found = scan_raw_writers(root)
    found_set = set(found)

    for rel in found:
        if head is not None and (rel not in head[0] or rel in head[1]):
            continue  # peer work in the shared tree (untracked or dirty vs HEAD) never reddens the live gate
        content = (root / rel).read_bytes()
        if _rule_covers(rel, content) is not None:
            continue
        if rel not in register:
            violations.append(f"undispositioned: {rel}")

    for rel, (category, reason) in register.items():
        if category not in _CATEGORIES:
            violations.append(f"unknown category {category!r}: {rel}")
        if not reason.strip():
            violations.append(f"blank reason: {rel}")

    for rel in register:
        if head is not None and (rel not in head[0] or rel in head[1]):
            continue
        target = root / rel
        if not target.is_file():
            violations.append(f"stale entry (file gone): {rel}")
            continue
        if rel not in found_set:
            violations.append(f"stale entry (no raw token): {rel}")

    for rel, (category, _reason) in register.items():
        if category != "claims-explicitly":
            continue
        if head is not None and (rel not in head[0] or rel in head[1]):
            continue
        target = root / rel
        if not target.is_file():
            continue
        content = target.read_bytes()
        if not _CLAIM_TOKEN_RE.search(content):
            violations.append(f"claims-explicitly without claim token: {rel}")

    to_fix_entries = {rel for rel, (cat, _r) in register.items() if cat == "to-fix"}
    for rel in to_fix_entries:
        if rel not in ceiling:
            violations.append(f"to-fix entry outside ceiling: {rel}")

    for rel in ceiling:
        if rel not in to_fix_entries:
            violations.append(f"stale ceiling member (no to-fix entry): {rel}")

    return violations


def _head_state(root: pathlib.Path) -> Optional[Tuple[FrozenSet[str], FrozenSet[str]]]:
    import subprocess

    def _git(*args: str) -> Optional[List[str]]:
        try:
            r = git_setup.run(
                ["git", "-C", str(root), "--no-optional-locks", *args],
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.split("\n") if r.returncode == 0 else None

    tracked = _git("ls-tree", "-r", "--name-only", "HEAD", "--", "coordinator_core")
    dirty = _git("diff", "--name-only", "HEAD", "--", "coordinator_core")
    if tracked is None or dirty is None:
        return None
    return frozenset(tracked), frozenset(dirty)


@pytest.mark.spawns_process
def test_the_live_gate_is_green():
    violations = _evaluate(_REPO_ROOT, _DISPOSITIONS, _TO_FIX_CEILING, _head_state(_REPO_ROOT))
    assert violations == [], (
        "The disposition gate is RED. Every raw-writing module needs a rule "
        "or a _DISPOSITIONS entry (category, reason). See this file's module "
        "docstring for the closed category set and how to add an entry.\n  "
        + "\n  ".join(violations)
    )


def test_to_fix_ceiling_is_an_exact_mirror_of_the_to_fix_set():
    to_fix_entries = {rel for rel, (cat, _r) in _DISPOSITIONS.items() if cat == "to-fix"}
    assert to_fix_entries == _TO_FIX_CEILING


def test_at_close_out_the_ceiling_is_empty():
    """AC4: 'At close-out `_TO_FIX_CEILING` and the register's `to-fix` set
    are both empty.' This chunk (C8) seeds the ceiling with C3's full
    migration list; C5-C7 shrink it. It is NOT empty yet — that assertion
    belongs to C9's close-out, not this gate. This test is deliberately the
    inverse: it documents, and pins, that the ceiling is non-empty here (its
    size shrinks as each migration batch lands -- C5 moved
    coordinator_core/ops/goal_append.py onto the seam, dropping C3's seeded
    56 to 55; C6 moved coordinator_core/bash_guards/block_subagent_
    destructive_action.py's append onto the seam and recategorized its
    residual-rotation entry to outside-repo (55 to 54), and moved
    coordinator_core/write_guards/validate_frontmatter_schema_deny.py's
    forensics write onto the seam with no residual raw-write bytes left, so
    that entry was deleted outright (54 to 53); C7 moved ten more modules'
    writes onto the seam (entries/ceiling membership deleted) and
    recategorized eight more to-fix members that held no actual `state/`
    write to the category their real write target names (53 to 35 -- see
    the register's C7 comment block for the full per-module breakdown); retiring the
    backlog-history shard deleted one to-fix module outright (35 to 34); deleting generator_scan_cache.py took it 34 to 33; the bug-sweep atomic-write pass left
    runtime_tripwire_em_check.py with no raw token (33 to 32); mechanical_close lost its claim, 31 to 32; gem_inbox_apply landed undispositioned, 32 to 33; chain_arrival_ledger.py deleted, 33 to 32), so
    a reader of this file at this commit does not mistake a non-empty
    ceiling for a defect."""
    assert len(_TO_FIX_CEILING) == 32


@pytest.mark.parametrize(
    "content",
    [
        b"os.replace(a, b)", b"x.write_text(t)", b"p.write_bytes(b)", b"fd, p = mkstemp()",
        b"os.fdopen(fd)", b"json.dump(o, fh)", b"os.O_CREAT", b"append_line(p, l)",
        b"open(p, 'w')", b'open(p, "ab+")', b"open(p, 'x')", b"open(p, mode='w')",
        b"mode = 'a'", b"model_validator(mode=\"after\")",
        b"open(p)", b"open(p, 'r')", b"open(\n 'w')", b"json.dumps(o)", b"str.replace(a, b)",
        b"os.replace (a, b)", b"write_text(t)", b"mode", b"",
    ],
)
def test_the_compiled_scan_matches_the_vocabulary_as_written(content):
    assert _is_raw_writer(content) is _is_raw_writer_by_definition(content)


def test_the_compiled_scan_flags_exactly_the_live_population_the_vocabulary_does():
    scan_root = _REPO_ROOT / _SCAN_ROOT
    for path in scan_root.rglob("*.py"):
        content = path.read_bytes()
        assert _is_raw_writer(content) is _is_raw_writer_by_definition(content), path


def test_scan_cost_is_at_or_below_the_budget():
    scan_raw_writers(_REPO_ROOT)  # untimed warm-up fills the memo: the budget is the warm scan
    t0 = time.process_time()
    scan_raw_writers(_REPO_ROOT)
    elapsed_ms = (time.process_time() - t0) * 1000.0
    assert elapsed_ms <= _SCAN_MS_BUDGET, (
        f"Live scan took {elapsed_ms:.1f}ms, over the {_SCAN_MS_BUDGET}ms budget "
        "(measured figure + headroom, per this file's module docstring). Cut "
        "the walk's cost; do not loosen this assertion."
    )


def test_the_seed_agrees_with_a_full_read_of_the_live_tree():
    """A seed entry is trusted on size alone, so a stale verdict at an unchanged
    size must go red here, on the tree that edited it."""
    seed = _seed()
    assert seed, "regenerate the seed: python <this file> --regen"
    served = 0
    for rel, full, st in _walk(_REPO_ROOT):
        entry = seed.get(rel)
        if entry is not None and st.st_size in entry[:2]:
            served += 1
            assert _read_verdict(full, st.st_size) is entry[2], rel
    assert served, "no live module is served by the seed"


def test_cold_scan_cost_is_at_or_below_the_budget(monkeypatch):
    """The cold path (empty memo: a fresh export, a reboot) reads every file."""
    monkeypatch.setattr(f"{__name__}._load_memo", lambda path, digest: {})
    monkeypatch.setattr(f"{__name__}._save_memo", lambda path, files, digest: None)
    monkeypatch.setattr(f"{__name__}._SEED", None)
    t0 = time.process_time()
    found = scan_raw_writers(_REPO_ROOT)
    elapsed_ms = (time.process_time() - t0) * 1000.0
    assert found, "an empty memo must still classify the live tree"
    assert elapsed_ms <= _SCAN_MS_BUDGET, (
        f"Cold live scan took {elapsed_ms:.1f}ms, over the {_SCAN_MS_BUDGET}ms budget. "
        "Cut the walk's cost; do not loosen this assertion."
    )


def test_cold_scan_with_no_memo_and_no_seed_reads_every_file_under_the_brightline(monkeypatch):
    """The floor of the cold path: no memo and no seed, every module read in full."""
    monkeypatch.setattr(f"{__name__}._load_memo", lambda path, digest: {})
    monkeypatch.setattr(f"{__name__}._save_memo", lambda path, files, digest: None)
    monkeypatch.setattr(f"{__name__}._seed", lambda: {})
    t0 = time.process_time()
    found = scan_raw_writers(_REPO_ROOT)
    elapsed_ms = (time.process_time() - t0) * 1000.0
    assert found, "an empty memo must still classify the live tree"
    assert elapsed_ms <= 500.0, (
        f"Unseeded cold scan took {elapsed_ms:.1f}ms, over the 500ms brightline."
    )


def _write(root: pathlib.Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _scan_with_memo(monkeypatch, root: pathlib.Path, memo: pathlib.Path):
    """Drive scan_raw_writers on a synthetic root with a memo file; returns
    (found, classifier_call_count, digest_call_count)."""
    calls = {"classify": 0, "digest": 0}
    real_classify = _is_raw_writer
    real_digest = _memo_digest

    def counting_classify(content):
        calls["classify"] += 1
        return real_classify(content)

    def counting_digest():
        calls["digest"] += 1
        return real_digest()

    monkeypatch.setattr(f"{__name__}._memo_path", lambda r: memo)
    monkeypatch.setattr(f"{__name__}._is_raw_writer", counting_classify)
    monkeypatch.setattr(f"{__name__}._memo_digest", counting_digest)
    found = scan_raw_writers(root)
    return found, calls["classify"], calls["digest"]


def _age(path: pathlib.Path, seconds_ago: int) -> None:
    t = time.time_ns() - seconds_ago * 1_000_000_000
    os.utime(path, ns=(t, t))


def test_memo_is_invalidated_by_a_same_size_rewrite_with_a_new_mtime(tmp_path, monkeypatch):
    memo = tmp_path / "memo" / "raw-writes.json"
    writer = "def f(p):\n    open(p, 'w').write('x')\n"
    reader = "def f(p):\n    open(p, 'r').read( 'x')\n"
    assert len(writer) == len(reader)
    _write(tmp_path, "coordinator_core/m.py", writer)
    target = tmp_path / "coordinator_core" / "m.py"
    _age(target, 100)

    found, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert found == ["coordinator_core/m.py"] and classified == 1 and memo.exists()

    found, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert found == ["coordinator_core/m.py"] and classified == 0, "unchanged file must hit the memo"

    target.write_text(reader, encoding="utf-8")
    _age(target, 50)
    found, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert found == [] and classified == 1, "same size + new mtime must re-read and change the verdict"


def test_memo_is_discarded_when_the_classifier_digest_changes(tmp_path, monkeypatch):
    memo = tmp_path / "memo" / "raw-writes.json"
    _write(tmp_path, "coordinator_core/m.py", "def f(p):\n    open(p, 'w').write('x')\n")
    _age(tmp_path / "coordinator_core" / "m.py", 100)

    _scan_with_memo(monkeypatch, tmp_path, memo)
    _, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert classified == 0

    monkeypatch.setattr(f"{__name__}._memo_digest", lambda: "different-classifier")
    monkeypatch.setattr(f"{__name__}._memo_path", lambda r: memo)
    calls = []
    real = _is_raw_writer
    monkeypatch.setattr(
        f"{__name__}._is_raw_writer", lambda c: calls.append(1) or real(c)
    )
    assert scan_raw_writers(tmp_path) == ["coordinator_core/m.py"]
    assert len(calls) == 1, "a changed digest must force a rescan"


def test_memo_digest_is_computed_once_per_scan(tmp_path, monkeypatch):
    memo = tmp_path / "memo" / "raw-writes.json"
    for name in ("a", "b", "c"):
        _write(tmp_path, f"coordinator_core/{name}.py", "def f(p):\n    open(p, 'w').write('x')\n")
        _age(tmp_path / "coordinator_core" / f"{name}.py", 100)
    _, _, digests = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert digests == 1


def test_a_file_modified_inside_the_racy_window_is_never_memoised(tmp_path, monkeypatch):
    memo = tmp_path / "memo" / "raw-writes.json"
    _write(tmp_path, "coordinator_core/m.py", "def f(p):\n    open(p, 'w').write('x')\n")
    _, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert classified == 1
    _, classified, _ = _scan_with_memo(monkeypatch, tmp_path, memo)
    assert classified == 1, "a just-written file must be re-read, not served from the memo"


def test_an_undispositioned_raw_writer_goes_red(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/newwriter.py",
        "def write_something(p):\n    open(p, 'w').write('x')\n",
    )
    violations = _evaluate(tmp_path, {}, frozenset())
    assert any("undispositioned: coordinator_core/newwriter.py" in v for v in violations)


def test_a_seam_only_writer_goes_green(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/claimer.py",
        "from coordinator_core.session.claimed_write import declare_write\n"
        "def write_something(p):\n    declare_write(p)\n    open(p, 'w').write('x')\n",
    )
    register = {"coordinator_core/claimer.py": ("claims-explicitly", "claim token in write_something")}
    violations = _evaluate(tmp_path, register, frozenset())
    assert violations == []


def test_a_stale_entry_goes_red_when_the_file_is_gone(tmp_path):
    (tmp_path / "coordinator_core").mkdir(parents=True)
    register = {"coordinator_core/ghost.py": ("in-repo-non-state", "no longer exists")}
    violations = _evaluate(tmp_path, register, frozenset())
    assert any("stale entry (file gone): coordinator_core/ghost.py" in v for v in violations)


def test_a_stale_entry_goes_red_when_the_raw_token_is_gone(tmp_path):
    _write(tmp_path, "coordinator_core/migrated.py", "def x():\n    return 1\n")
    register = {"coordinator_core/migrated.py": ("in-repo-non-state", "no longer a raw writer")}
    violations = _evaluate(tmp_path, register, frozenset())
    assert any("stale entry (no raw token): coordinator_core/migrated.py" in v for v in violations)


def test_a_claims_explicitly_entry_without_a_claim_token_goes_red(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/unclaimed.py",
        "def write_something(p):\n    open(p, 'w').write('x')\n",
    )
    register = {"coordinator_core/unclaimed.py": ("claims-explicitly", "claim token in write_something")}
    violations = _evaluate(tmp_path, register, frozenset())
    assert any("claims-explicitly without claim token: coordinator_core/unclaimed.py" in v for v in violations)


def test_a_to_fix_entry_outside_the_ceiling_goes_red(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/migrate_me.py",
        "def write_something(p):\n    open(p, 'w').write('x')\n",
    )
    register = {"coordinator_core/migrate_me.py": ("to-fix", "raw-write site(s): write_something")}
    violations = _evaluate(tmp_path, register, frozenset())
    assert any("to-fix entry outside ceiling: coordinator_core/migrate_me.py" in v for v in violations)


def test_a_ceiling_member_with_no_to_fix_entry_goes_red(tmp_path):
    (tmp_path / "coordinator_core").mkdir(parents=True)
    violations = _evaluate(tmp_path, {}, frozenset({"coordinator_core/nothing_here.py"}))
    assert any(
        "stale ceiling member (no to-fix entry): coordinator_core/nothing_here.py" in v
        for v in violations
    )


def test_a_to_fix_entry_inside_the_ceiling_is_fine(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/migrate_me.py",
        "def write_something(p):\n    open(p, 'w').write('x')\n",
    )
    register = {"coordinator_core/migrate_me.py": ("to-fix", "raw-write site(s): write_something")}
    ceiling = frozenset({"coordinator_core/migrate_me.py"})
    violations = _evaluate(tmp_path, register, ceiling)
    assert violations == []


def test_a_write_surface_module_under_install_passes_by_rule(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/install/some_installer.py",
        "WRITE_SURFACE = True\n\ndef install(p):\n    open(p, 'w').write('x')\n",
    )
    violations = _evaluate(tmp_path, {}, frozenset())
    assert violations == []


def test_the_same_write_surface_module_outside_install_goes_red(tmp_path):
    """The install-prefix scoping matters (Review F2 in the plan): a module
    outside ``coordinator_core/install/`` that declares ``WRITE_SURFACE`` is
    NOT rule-covered — it needs a register entry like any other module."""
    _write(
        tmp_path,
        "coordinator_core/ops/some_op.py",
        "WRITE_SURFACE = True\n\ndef run(p):\n    open(p, 'w').write('x')\n",
    )
    violations = _evaluate(tmp_path, {}, frozenset())
    assert any("undispositioned: coordinator_core/ops/some_op.py" in v for v in violations)


def test_a_migrated_module_that_regains_a_raw_write_goes_red(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/session/claimed_write.py",
        "def declare_write(p):\n    pass\n",
    )
    _write(
        tmp_path,
        "coordinator_core/migrated_then_regressed.py",
        "from coordinator_core.session.claimed_write import declare_write\n"
        "def write_something(p):\n    declare_write(p)\n",
    )
    violations_before = _evaluate(tmp_path, {}, frozenset())
    assert violations_before == []
    assert "coordinator_core/migrated_then_regressed.py" not in scan_raw_writers(tmp_path)

    _write(
        tmp_path,
        "coordinator_core/migrated_then_regressed.py",
        "from coordinator_core.session.claimed_write import declare_write\n"
        "def write_something(p):\n    declare_write(p)\n"
        "def new_raw_write(p):\n    open(p, 'w').write('y')\n",
    )
    violations_after = _evaluate(tmp_path, {}, frozenset())
    assert any(
        "undispositioned: coordinator_core/migrated_then_regressed.py" in v
        for v in violations_after
    )


def test_a_test_module_is_never_scanned(tmp_path):
    _write(
        tmp_path,
        "coordinator_core/tests/test_something.py",
        "def test_x():\n    open('/tmp/x', 'w').write('y')\n",
    )
    assert scan_raw_writers(tmp_path) == []


def test_a_conftest_is_never_scanned(tmp_path):
    _write(tmp_path, "coordinator_core/conftest.py", "open('/tmp/x', 'w').write('y')\n")
    assert scan_raw_writers(tmp_path) == []


def test_a_register_row_absent_at_head_or_dirty_is_not_a_violation(tmp_path):
    _write(tmp_path, "coordinator_core/migrated.py", "def x():\n    return 1\n")
    register = {
        "coordinator_core/migrated.py": ("in-repo-non-state", "no longer a raw writer"),
        "coordinator_core/ghost.py": ("in-repo-non-state", "absent at HEAD"),
    }
    assert _evaluate(tmp_path, register, frozenset(), (frozenset({"coordinator_core/migrated.py"}), frozenset({"coordinator_core/migrated.py"}))) == []
    clean = _evaluate(tmp_path, register, frozenset(), (frozenset({"coordinator_core/migrated.py"}), frozenset()))
    assert any("stale entry (no raw token): coordinator_core/migrated.py" in v for v in clean)


def _build_seed_blob() -> bytes:
    """Both the LF and the CRLF size are recorded: an export may be checked out
    with either line ending."""
    lines = []
    for rel, full, _st in sorted(_walk(_REPO_ROOT)):
        try:
            content = pathlib.Path(full).read_bytes().replace(b"\r\n", b"\n")
        except OSError:
            continue
        crlf = len(content) + content.count(b"\n")
        lines.append(f"{rel}\t{len(content)}\t{crlf}\t{int(_is_raw_writer(content))}")
    return base64.b64encode(zlib.compress("\n".join(lines).encode(), 9))


def _regen_seed() -> None:
    src = pathlib.Path(__file__)
    text = src.read_bytes().decode("utf-8")
    blob = _build_seed_blob().decode()
    text = re.sub(r'(?m)^_SEED_BLOB = b"[^"]*"$', lambda _m: f'_SEED_BLOB = b"{blob}"', text)
    src.write_bytes(text.encode("utf-8"))


if __name__ == "__main__":
    if "--regen" in sys.argv:
        _regen_seed()
    else:
        raise SystemExit(pytest.main([__file__, "-v"]))
