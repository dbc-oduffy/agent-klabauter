"""
coordinator_core.ops.ceremony.tests.test_real_git_fixture_boundary

Guards the mock-vs-real git boundary in this test package: enumerates every
``test_*.py`` module that imports ``fixtures.real_git`` and asserts the set
equals a hardcoded allowlist. Most suites in this directory deliberately
mock git (see e.g. test_wsc_commit.py's "Patched in tests -- do NOT call
real git in test assertions"); a new import of the real-git fixture module
should be a deliberate, reviewed allowlist edit, not a silent accident that
hands real git to a suite that never meant to see it.

Spec backlink: docs/plans/2026-07-27-computed-commit-mechanism-selection.md
chunk C2.
"""

from __future__ import annotations

import re
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent

# test_commit_scoped.py (C3, docs/plans/2026-07-27-computed-commit-
# mechanism-selection.md) is the first deliberate, reviewed real-git
# crossing: index/worktree divergence -- the thing the commit-mechanism
# selector has to tell apart -- cannot be exhibited by a mocked git.
# (test_wsc_tail_trailer_divergence.py, C10 of the same plan, was the
# second; the module no longer exists in this package, so its allowlist
# entry was removed 2026-09-06 rather than left naming a dead file.)
# test_commit_scoped_trailer_replay.py (C10-remainder / AC18, same plan) is
# the third: it proves the diverged (commit-tree) branch replays the
# prepare-commit-msg hook's Session-Id/Deliverable-Id trailers, which
# real git hooks (installed into a real .git/hooks/) are needed to exhibit.
# test_post_commit_tail.py (route-tail-commits-through-commit_scoped fix)
# is the fourth: it proves its post-commit follow-up commit
# (`_commit_and_push_origin_stub_close`) now routes through
# `git_native.commit_scoped` rather than a raw `add_paths` +
# `commit_with_message_file` pair, so a peer's deliberately-staged
# partial-hunk content on a path in the follow-up commit's own path set
# survives -- the same divergence real git alone can exhibit.
# Extend this set deliberately when a further suite adds real-git coverage
# -- see fixtures/real_git.py's module docstring for why that's a reviewed
# crossing, not a convenience import.
# The in-process-commit suites are the sixth through eighth, all from
# docs/plans/2026-08-22-a-commit-is-one-spawn-not-eleven.md: each asserts a
# property of git's OWN on-disk formats -- packfiles, packed-refs, the split
# index, linked worktrees, the tree spine -- which is not a thing a mocked
# git has to exhibit at all. test_commit_authored_new_file.py is the ninth,
# and additionally installs real hooks into a real .git/hooks/ to prove that
# NONE of them fires: a mocked git cannot fail that assertion, which is the
# whole reason the assertion is worth making.
#
# Added 2026-10-02: test_commit_leaves_index_agreeing_with_head.py -- the
# falsifier helper `assert_commit_leaves_index_agreeing_with_head`'s own
# suite. Index/HEAD divergence is a property of git's on-disk index, which a
# mocked git cannot exhibit, and the helper exists to be proven red against
# a real `commit_scoped`.
#
# Added 2026-09-06, three reviewed crossings landed by peer work since this
# set was last edited. Each is here because its oracle is a REAL git side
# effect, which is exactly the class a mock cannot exhibit:
#   - test_no_interpreter_on_commit.py (C6, docs/plans/2026-08-30-who-
#     pushes-and-when.md) -- patches `subprocess.Popen` around a real commit
#     through both entrypoints and asserts no Python-interpreter child was
#     spawned. A mocked git would only prove the mock spawns nothing.
#   - test_post_commit_tail_completion_fold.py (AC5, state/handoffs/
#     2026-08-29-rebuild-completion-reconcile-commits-under-the-bar.md) --
#     folds a LATE-LANDING real commit's sha into a completion entry's
#     `commits:` list; the sha has to come from a commit that really landed.
#   - test_commit_cas_freshness.py (C1, docs/plans/2026-08-27-the-commit-op-
#     resolves-one-pass-context.md) -- pins the index compare-and-swap
#     REFUSAL against a simulated peer write to a real `.git/index`; the CAS
#     comparand is git's own on-disk stat identity.
# test_commit_authored_new_file_onto_ref.py: `onto_ref=` lands on a ref HEAD
# does not name; the oracle is the real ref/HEAD/worktree state after the
# in-process commit, which a mocked git cannot exhibit.
# test_commit_via_head_spine_refuses_machine_local_path.py: the oracle is real
# git state -- HEAD unchanged after the refusal, the sibling path really
# committed -- which a mocked git cannot fail.
# test_publish_allowlist_admission.py: the drift leg fires only on a path
# git reports as newly added; that status comes from a real index.
# test_commit_scoped_agent_provenance.py: the oracle is the trailers on a really
# landed commit, which a mocked git cannot exhibit.
_ALLOWED_REAL_GIT_IMPORTERS: frozenset[str] = frozenset({
    "test_build_new_file_commit.py",
    "test_commit_admission.py",
    "test_commit_authored_content_edges.py",
    "test_commit_authored_new_file.py",
    "test_commit_authored_new_file_onto_ref.py",
    "test_commit_cas_freshness.py",
    "test_commit_leaves_index_agreeing_with_head.py",
    "test_commit_path_legality.py",
    "test_commit_scoped.py",
    "test_commit_scoped_agent_provenance.py",
    "test_commit_scoped_atlas_freshness.py",
    "test_commit_scoped_edges.py",
    "test_commit_scoped_in_process.py",
    "test_commit_scoped_trailer_replay.py",
    "test_commit_v2_atlas_freshness.py",
    "test_derived_artifact_admission.py",
    "test_commit_via_head_spine_refuses_machine_local_path.py",
    "test_derived_artifact_admission.py",
    "test_no_interpreter_on_commit.py",
    "test_post_commit_tail.py",
    "test_post_commit_tail_completion_fold.py",
    "test_publish_allowlist_admission.py",
    "test_skill_weight_admission.py",
    "test_untracked_declared_write_never_empty_blob.py",
})

_IMPORT_PATTERN = re.compile(
    r"from\s+\.fixtures\.real_git\s+import"
    r"|from\s+fixtures\.real_git\s+import"
    r"|from\s+\.fixtures\s+import\s+real_git"
    r"|import\s+.*fixtures\.real_git"
)


def _importers_of_real_git() -> set[str]:
    importers: set[str] = set()
    for path in sorted(_TESTS_DIR.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if _IMPORT_PATTERN.search(text):
            importers.add(path.name)
    return importers


def test_real_git_importers_match_allowlist() -> None:
    actual = _importers_of_real_git()
    expected = set(_ALLOWED_REAL_GIT_IMPORTERS)
    assert actual == expected, (
        "The set of test modules importing fixtures.real_git changed. This "
        "directory deliberately mocks git in its suites; importing real "
        "git is a reviewed crossing (see fixtures/real_git.py's module "
        "docstring), not a convenience.\n"
        f"  currently importing: {sorted(actual)}\n"
        f"  allowlisted:         {sorted(expected)}\n"
        "If this is a deliberate, reviewed addition, add the module name "
        "to _ALLOWED_REAL_GIT_IMPORTERS in this file. If it is not "
        "deliberate, stop importing real git into that suite."
    )
