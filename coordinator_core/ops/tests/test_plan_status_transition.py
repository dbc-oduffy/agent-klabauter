"""Characterization tests for coordinator_core.ops.plan_status_transition.

Golden-oracle-derived: each case was hand-run against the node CLI
(coordinator-content-repo coordinator/bin/plan-status-transition.js) during the port to
capture exact stdout/stderr text and exit codes, then reproduced here.

Port source: coordinator/bin/plan-status-transition.js (coordinator-content-repo)
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.frontmatter import read_fm_field_unquoted, split_frontmatter
from coordinator_core.testing import git_setup
from coordinator_core.ops.plan_status_transition import (
    _read_and_normalize_status,
    _resolve_worktree_root_and_check_containment,
    main,
)
from coordinator_core.testing import symlink_capability
from coordinator_core.win_portability import no_console_creationflags
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

# Golden-oracle cases pin `main`'s real HEAD-commit and porcelain-status reads
# against an actual git repo — the CLI's stdout/exit-code contract was captured
# by hand-running the node CLI against real git state, so a mocked git would
# validate the fixture harness, not the port's fidelity to it.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_GIT_ENV_KEYS = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _ensure_git_repo(tmp_path: Path) -> None:
    """Idempotently `git init` tmp_path, WITH an initial commit.

    2026-08-04 (C6, docs/plans/2026-08-04-terminal-state-propagation-join-keys.md):
    `_stamp_implemented`'s flip write routes through `locked_rmw`, which requires
    a resolvable git repo root for its lock-sidecar location.

    2026-08-06 (commit-authored-content reroute): `_commit_plan_flip` now routes
    through `git_native.commit_authored_content`, which REQUIRES a resolvable
    `HEAD` (it runs `git rev-parse HEAD` as its first step) — a bare `git init`
    with zero commits leaves `HEAD` unresolvable (`fatal: ambiguous argument
    'HEAD'`). An initial empty commit is made here so `HEAD` always resolves;
    the REALISTIC fixture shape a plan-bearing repo actually has. Tests
    exercising the deliberately-empty-repo / genuinely-untracked-plan cases use
    their own bespoke setup instead of this helper (see
    `test_no_head_plan_flips_on_disk_and_skips_commit` /
    `test_untracked_plan_flips_on_disk_and_skips_commit` below).
    """
    if (tmp_path / ".git").exists():
        return
    import os

    env = {**os.environ, **_GIT_ENV_KEYS}
    git_setup.run(
        ["git", "init"], cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    (tmp_path / ".gitkeep").write_text("", encoding="utf-8")
    git_setup.run(
        ["git", "add", "--", ".gitkeep"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )


def _track(tmp_path: Path, p: Path) -> None:
    """`git add` + `git commit` the given path — makes it present in HEAD.

    `commit_authored_content` refuses a path absent from `HEAD` (DR-272 §
    3.3), so any test exercising a REAL commit attempt (as opposed to the
    deliberate skip-commit cases) needs its plan file tracked in HEAD before
    `stamp-implemented` runs, mirroring how a plan document actually reaches
    this op in production (committed by an earlier authoring session, not
    materialized fresh in the same commit as its own status flip).
    """
    import os

    env = {**os.environ, **_GIT_ENV_KEYS}
    rel = p.relative_to(tmp_path)
    git_setup.run(
        ["git", "add", "--", str(rel)],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "commit", "-m", f"seed {rel}"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )


def _write(tmp_path: Path, name: str, body: str) -> Path:
    _ensure_git_repo(tmp_path)
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    _track(tmp_path, p)
    return p


# ---------------------------------------------------------------------------
# stamp-implemented — flip cases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["draft", "reviewed", "approved", "executing"])
def test_flippable_status_flips_to_implemented(tmp_path: Path, capsys: pytest.CaptureFixture[str], status) -> None:
    p = _write(tmp_path, "p.md", f"---\ntitle: T\nstatus: {status}\nowner: x\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    out = capsys.readouterr().out
    assert f'status "{status}" → implemented' in out
    assert p.read_text(encoding="utf-8") == (
        "---\ntitle: T\nstatus: implemented\nowner: x\n---\n\nBody.\n"
    )


def test_double_quoted_status_value_is_unquoted_before_matrix_check(tmp_path: Path) -> None:
    # A-F3 parity: node oracle's readFmField (schema.js) is quote-aware;
    # coordinator_core.frontmatter.primitives.read_fm_field deliberately is
    # not (callers unquote locally, per memo_transition.py convention) --
    # this op does its own unquote (see _unquote_scalar) to match.
    p = _write(
        tmp_path, "plan.md",
        '---\ntitle: Test plan\ncreated: 2026-07-09\nauthor: test\nstatus: "draft"\n---\n\n# Body\n\nSome content.\n',
    )
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert 'status: implemented' in p.read_text(encoding="utf-8")


def test_status_with_trailing_inline_comment_flips_to_implemented(tmp_path: Path) -> None:
    # 2026-07-21 regression: state/improvement-queue/2026-07-21-stamp-plan-
    # implemented-fails-on-a-yaml-l-d99ba60c03cb.yaml -- `status: executing  #
    # authorized ...` is YAML-legal (a `#` preceded by whitespace starts a
    # comment) and YAML itself parses the value as bare `executing`, but the
    # raw read_fm_field text used to reach the set lookup unstripped and
    # fail-loud. This is the exact failing case from the queue entry.
    #
    # The comment is stripped for the SET LOOKUP only -- it SURVIVES into the
    # rewritten line (2026-08-01, example-cockpit-repo memo): a stamp that silently
    # deleted the qualifier left the plan overclaiming its own completion.
    p = _write(
        tmp_path, "p.md",
        "---\nstatus: executing  # authorized 2026-07-21 (body-sha ffc19fc)\n---\n\nBody.\n",
    )
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == (
        "---\nstatus: implemented  # authorized 2026-07-21 (body-sha ffc19fc)\n---\n\nBody.\n"
    )


def test_status_without_comment_is_unaffected(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: executing\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\n---\n\nBody.\n"


def test_status_with_tab_preceded_comment_flips_to_implemented(tmp_path: Path) -> None:
    # _TRAILING_COMMENT_RE's character class is `[ \t]` -- a tab-preceded `#`
    # is also a comment opener, not just a space-preceded one. Every other
    # comment-strip test in this file uses a space; this pins the tab branch.
    p = _write(
        tmp_path, "p.md",
        "---\nstatus: executing\t# note\n---\n\nBody.\n",
    )
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\t# note\n---\n\nBody.\n"


def test_comment_only_status_value_reports_no_status_field(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `status: #note` -- a comment with no real value before it. YAML parses
    # this as an absent/null status. read_fm_field's own `\s*` already
    # consumed the whitespace before the `#`, so the raw captured text starts
    # at index 0 with `#` -- the trailing-comment regex's lookbehind cannot
    # match at string-start, so without the explicit comment-only check this
    # would surface a garbled `unexpected current status "#note"` instead of
    # the clear "no status field" diagnostic a genuinely missing key gets.
    original = "---\nstatus: #note\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    assert 'no "status" field found' in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_quoted_status_with_trailing_comment_reports_clear_diagnostic(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `status: "draft"  # note` -- a quoted value followed by an inline
    # comment. The comment-strip is a no-op on anything that looks quoted
    # (defers to unquote_yaml_scalar), but unquote_yaml_scalar also fails to
    # strip the quotes here because the raw text no longer *ends* with `"`
    # (it ends with the comment text) -- surfacing a garbled
    # `unexpected current status "\"draft\"  # note"` without the explicit
    # quoted-scalar-plus-trailing-comment check.
    original = '---\nstatus: "draft"  # note\n---\n\nBody.\n'
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "quoted-scalar-plus-trailing-comment" in err
    assert p.read_text(encoding="utf-8") == original


def test_quoted_status_with_hash_inside_quotes_is_not_comment_stripped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Quotes protect everything inside, including a literal '#' -- the
    # comment-strip must not fire inside a quoted scalar. No flippable status
    # value contains a literal '#' (the matrix is a closed set of bare words),
    # so a quoted value carrying one can never itself successfully flip; the
    # correctness property under test is that the '#1' survives unquoting
    # completely intact (proving comment-strip did not fire on it) rather than
    # being stripped to "draft" (which WOULD flip) or mangled into some other
    # shape -- both of which would indicate the quote guard failed.
    original = '---\nstatus: "draft #1"\n---\n\nBody.\n'
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    assert 'unexpected current status "draft #1"' in capsys.readouterr().err
    # File is untouched on the error path.
    assert p.read_text(encoding="utf-8") == original


def test_terminal_status_with_trailing_comment_is_still_a_no_op(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: implemented  # note\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    out = capsys.readouterr().out
    assert 'status "implemented" is terminal/deferred — no-op' in out
    assert p.read_text(encoding="utf-8") == original


def test_flip_preserves_preamble_and_body_verbatim(tmp_path: Path) -> None:
    p = _write(
        tmp_path, "p.md",
        "\n<!-- lead comment -->\n---\nstatus: draft\n---\n\nBody line 1.\nBody line 2.\n",
    )
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == (
        "\n<!-- lead comment -->\n---\nstatus: implemented\n---\n\nBody line 1.\nBody line 2.\n"
    )


def test_crlf_normalized_to_lf_before_rewrite(tmp_path: Path) -> None:
    _ensure_git_repo(tmp_path)
    p = tmp_path / "p.md"
    p.write_bytes(b"---\r\nstatus: draft\r\n---\r\n\r\nBody.\r\n")
    _track(tmp_path, p)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\n---\n\nBody.\n"


# ---------------------------------------------------------------------------
# stamp-implemented — no-op / terminal cases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["implemented", "superseded", "abandoned", "deferred"])
def test_terminal_status_is_no_op(tmp_path: Path, capsys: pytest.CaptureFixture[str], status) -> None:
    original = f"---\nstatus: {status}\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    out = capsys.readouterr().out
    assert f'status "{status}" is terminal/deferred — no-op' in out
    assert p.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# stamp-implemented — error cases (negative corpus)
# ---------------------------------------------------------------------------

def test_missing_verb(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main([])
    assert rc == 1
    assert "unknown verb: (none)" in capsys.readouterr().err


def test_unknown_verb(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["bogus-verb"])
    assert rc == 1
    assert "unknown verb: bogus-verb" in capsys.readouterr().err


def test_missing_plan_flag(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["stamp-implemented"])
    assert rc == 1
    assert "requires --plan <path>" in capsys.readouterr().err


def test_file_not_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "nope.md"
    rc = main(["stamp-implemented", "--plan", str(missing)])
    assert rc == 1
    assert "plan not found" in capsys.readouterr().err


def test_no_frontmatter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "Just text, no frontmatter.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    assert "no parseable YAML frontmatter" in capsys.readouterr().err


def test_no_status_field(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\ntitle: no status\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    assert 'no "status" field found' in capsys.readouterr().err


def test_unexpected_status_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: bogus\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    err = capsys.readouterr().err
    assert 'unexpected current status "bogus"' in err
    assert "draft, reviewed, approved, executing" in err


def test_unknown_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p), "--bogus", "x"])
    assert rc == 1
    assert "unknown argument: --bogus" in capsys.readouterr().err


def test_flag_missing_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["stamp-implemented", "--plan"])
    assert rc == 1
    assert "flag requires a value: --plan" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# deliverable_id is a JOIN KEY, not echoed text (break-class fix, 2026-08-04)
#
# `_stamp_implemented` hands this value to `deliverable.cascade_terminal`,
# which exact-string-compares it against each live handoff's own PARSED
# frontmatter `deliverable_id` (quotes already stripped on that side). Reading
# it with the raw `read_fm_field` meant a conventionally-quoted
# `deliverable_id: "dlv-…"` arrived carrying its quote characters and joined
# against nothing.
#
# Observed live 2026-08-04: a plan stamped `implemented` reported `no live
# handoff carries deliverable_id='"dlv-ownership-inherited-at-dispatch-engine-
# o-7f2281"'` while the matching handoff sat in state/handoffs/; the cascade
# advanced nothing and the handoff was shipped by hand.
#
# NEGATIVE SPEC: this failure is SILENT by construction and no verdict-only
# assertion catches it -- an empty candidate set is indistinguishable from
# "correctly nothing to cascade", and the op reports success either way. These
# pins therefore assert on the VALUE HANDED TO THE CASCADE, never on the exit
# code.
# ---------------------------------------------------------------------------

def _capture_cascade_key(monkeypatch):
    """Record the deliverable_id `_stamp_implemented` hands to the cascade."""
    from coordinator_core.ops import plan_status_transition as pst

    seen: list = []

    def _fake_run_cascade(plan_path, deliverable_id, ship_sha: str = "") -> int:
        seen.append(deliverable_id)
        return 0

    monkeypatch.setattr(pst, "_run_cascade", _fake_run_cascade)
    return seen


@pytest.mark.parametrize(
    "fm_line",
    [
        'deliverable_id: "dlv-abc-123"',   # double-quoted — the live failure
        "deliverable_id: 'dlv-abc-123'",   # single-quoted
        "deliverable_id: dlv-abc-123",     # bare — must be unaffected
    ],
)
def test_deliverable_id_reaches_cascade_unquoted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fm_line) -> None:
    seen = _capture_cascade_key(monkeypatch)
    p = _write(
        tmp_path, "p.md",
        f"---\ntitle: T\nstatus: draft\n{fm_line}\n---\n\nBody.\n",
    )
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert seen == ["dlv-abc-123"], (
        f"join key must reach the cascade unquoted; got {seen!r} from {fm_line!r}"
    )


def test_deliverable_id_quoting_style_does_not_change_the_join_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All three spellings must produce a byte-identical join key.

    Pinned as its own case because the defect was an ASYMMETRY between the two
    sides of a join, not a bad value in isolation -- the plan side and the
    handoff side must agree regardless of how either file was authored.
    """
    keys = []
    for i, fm_line in enumerate(
        ['deliverable_id: "dlv-x"', "deliverable_id: 'dlv-x'", "deliverable_id: dlv-x"]
    ):
        seen = _capture_cascade_key(monkeypatch)
        p = _write(
            tmp_path, f"p{i}.md",
            f"---\ntitle: T\nstatus: draft\n{fm_line}\n---\n\nBody.\n",
        )
        assert main(["stamp-implemented", "--plan", str(p)]) == 0
        keys.extend(seen)
    assert len(set(keys)) == 1, f"quoting style leaked into the join key: {keys!r}"


def test_deliverable_id_with_trailing_comment_reaches_cascade_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`read_fm_field_unquoted` comment-strips as well as unquotes -- the same
    treatment `status` already gets a few lines above the fixed call site."""
    seen = _capture_cascade_key(monkeypatch)
    p = _write(
        tmp_path, "p.md",
        "---\ntitle: T\nstatus: draft\ndeliverable_id: dlv-abc  # minted 2026-08-04\n---\n\nBody.\n",
    )
    assert main(["stamp-implemented", "--plan", str(p)]) == 0
    assert seen == ["dlv-abc"]


# ---------------------------------------------------------------------------
# C2a — path containment guard (docs/plans/2026-08-06-writer-side-commit-
# ownership-lock-gap.md § C2a): `--plan` must resolve under the git worktree
# this op resolved for it. Mirrors queue_close's `contained_path` guard --
# same helper, same refuse-on-None semantics, same "escapes" diagnostic
# style -- with the whole worktree (not one fixed subdirectory) as the
# allowed root; see plan_status_transition.py's module docstring "Path
# containment" section for why the root differs from queue_close's single
# fixed directory.
# ---------------------------------------------------------------------------

def test_in_containment_plan_path_flips_normally(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\n---\n\nBody.\n"


@symlink_capability.requires_symlink_capability
def test_out_of_containment_plan_path_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `worktree` is a resolved git repo; `outside` is a SIBLING directory
    # (not nested under `worktree`). `--plan` names a SYMLINK that lives
    # inside `worktree` (so `_worktree_root`'s `git rev-parse
    # --show-toplevel`, run with cwd = the symlink's own unresolved parent
    # directory, resolves `worktree` normally) but whose target is the real
    # file over in `outside` -- `contained_path`'s post-`.resolve()` check
    # follows the symlink and finds the real file outside the resolved
    # worktree root, the exact "resolved a worktree, but the resolved
    # candidate escapes it" shape this guard exists to refuse before ever
    # reaching a flip/commit attempt (mirrors `contained_path`'s own
    # documented symlink-safety contract).
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _ensure_git_repo(worktree)
    outside = tmp_path / "outside"
    outside.mkdir()
    original = "---\nstatus: draft\n---\n\nBody.\n"
    real = outside / "p.md"
    real.write_text(original, encoding="utf-8")
    link = worktree / "p-link.md"
    link.symlink_to(real)

    rc = main(["stamp-implemented", "--plan", str(link)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "escapes the resolved git worktree" in err
    # Refused before any write -- file is untouched.
    assert real.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Commit-authored-content reroute (2026-08-06, C3, DR-272 Defect 1) — skip-
# commit on an untracked plan / no-HEAD repo, EM decision: an op whose
# contract is in-place mutation must not be the thing that first-commits a
# file into git. The flip still lands on disk and the CLI still exits 0;
# only the commit is skipped, with a clear operator-facing diagnostic.
# ---------------------------------------------------------------------------

def test_untracked_plan_flips_on_disk_and_skips_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A repo WITH a HEAD (the ordinary initial-commit shape), but the plan
    # file itself was written directly to disk and never `git add`/committed
    # -- absent from HEAD. `commit_authored_content` would refuse this path;
    # `_stamp_implemented` must detect that BEFORE attempting the commit and
    # skip it cleanly rather than surface that refusal as a flip failure.
    _ensure_git_repo(tmp_path)
    p = tmp_path / "p.md"
    p.write_text("---\nstatus: draft\n---\n\nBody.\n", encoding="utf-8")
    # Deliberately NOT tracked via _track().

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    # Status flip landed on disk...
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\n---\n\nBody.\n"
    # ...but was left uncommitted.
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", "p.md"],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=15,
        **no_console_creationflags(),
    )
    assert status.stdout.strip().startswith("??"), (
        f"expected the plan to remain untracked (never first-committed): {status.stdout!r}"
    )
    err = capsys.readouterr().err
    assert "not tracked in git" in err
    assert "left uncommitted" in err


# ---------------------------------------------------------------------------
# stamp-superseded (C2, docs/plans/2026-08-06-<this-plan>.md)
# ---------------------------------------------------------------------------

def test_stamp_superseded_survives_cp1252_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    p = _write(tmp_path, "p.md", "---\ntitle: T\nstatus: draft\n---\n\nBody.\n")
    successor = _write(tmp_path, "successor.md", "---\ntitle: S\nstatus: draft\n---\n\nBody.\n")
    raw = io.BytesIO()
    wrapper = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", wrapper)
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 0
    assert "status: superseded" in p.read_text(encoding="utf-8")
    assert "superseded" in raw.getvalue().decode("utf-8", errors="replace")


def test_stamp_superseded_happy_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\ntitle: T\nstatus: draft\n---\n\nBody.\n")
    successor = _write(tmp_path, "successor.md", "---\ntitle: S\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 0
    out = capsys.readouterr().out
    assert f'status "draft" → superseded (by {successor})' in out
    text = p.read_text(encoding="utf-8")
    assert "status: superseded" in text
    # `successor` carries native path separators (backslashes on Windows) --
    # a Windows path containing `:` (drive letter) forces `serialize_yaml_scalar`
    # to single-quote the written scalar (`:` is a YAML structural character).
    # Single-quoted YAML does NOT interpret `\` as an escape, so the value
    # round-trips intact through the documented reader
    # (`read_fm_field_unquoted`/`unquote_yaml_scalar`) that every real
    # consumer of `superseded_by` uses -- assert against THAT contract, not
    # against unquoted on-disk bytes the writer never promised to emit.
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "superseded_by") == str(successor)


def test_stamp_superseded_missing_by_fails_loud(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p)])
    assert rc == 1
    assert "requires --by" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == "---\nstatus: draft\n---\n\nBody.\n"


def test_stamp_superseded_by_nonexistent_plan_fails_loud(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    missing_successor = tmp_path / "nope.md"
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(missing_successor)])
    assert rc == 1
    assert "--by path not found" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == "---\nstatus: draft\n---\n\nBody.\n"


def test_stamp_superseded_already_superseded_is_no_op(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: superseded\nsuperseded_by: other.md\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    successor = _write(tmp_path, "successor.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 0
    out = capsys.readouterr().out
    assert 'status "superseded" is already superseded — no-op' in out
    assert p.read_text(encoding="utf-8") == original


def test_stamp_superseded_refuses_terminal_source_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    successor = _write(tmp_path, "successor.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "already terminal at status \"implemented\"" in err
    assert p.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# stamp-implemented — AC-table-open-rows advisory warning (cross-repo memo
# 2026-08-10-example-retrieval-repo-em-close-out-stamps-implemented-without-reading-
# the-ac-table.md)
# ---------------------------------------------------------------------------

_AC_OPEN_TABLE = (
    "## Acceptance Criteria\n\n"
    "| ID | Criterion | Status |\n"
    "| --- | --- | --- |\n"
    "| AC-1 | Thing one works | done |\n"
    "| AC-2 | Thing two works | pending |\n"
)

_AC_RESOLVED_TABLE = (
    "## Acceptance Criteria\n\n"
    "| ID | Criterion | Status |\n"
    "| --- | --- | --- |\n"
    "| AC-1 | Thing one works | done |\n"
    "| AC-2 | Thing two works | ✅ |\n"
)


def test_stamp_implemented_warns_on_open_ac_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: draft\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "advisory AC cell(s) unticked" in err
    assert "not a gate" in err
    assert "WARNING" not in err
    assert "AC-2" in err
    assert "AC-1" not in err.split("unticked")[1].split("\n")[0].replace("AC-2", "")


def test_stamp_implemented_silent_when_ac_table_resolved(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: draft\n---\n\n{_AC_RESOLVED_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING" not in err
    assert "unticked" not in err


def test_stamp_implemented_silent_when_no_ac_heading(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING" not in err
    assert "unticked" not in err


def test_stamp_implemented_silent_on_malformed_ac_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = "---\nstatus: draft\n---\n\n## Acceptance Criteria\n\nJust prose, no table.\n"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING" not in err
    assert "unticked" not in err


def test_stamp_implemented_ac_warning_never_changes_exit_code_or_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: draft\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "status \"draft\" → implemented" in captured.out
    split = split_frontmatter(p.read_text(encoding="utf-8"))
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "status") == "implemented"


def test_stamp_implemented_no_ac_warning_on_terminal_no_op(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: implemented\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING" not in err
    assert "unticked" not in err


# ---------------------------------------------------------------------------
# main() — --by rejected on stamp-implemented
# ---------------------------------------------------------------------------


def test_stamp_implemented_rejects_by_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: draft\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p), "--by", "some-session-id"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "does not accept --by" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_superseded_by_flag_still_works(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    successor = _write(tmp_path, "successor.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 0
    out = capsys.readouterr().out
    assert f'status "draft" → superseded (by {successor})' in out


# ---------------------------------------------------------------------------
# stamp-implemented — --override-reason (completeness-verdict override,
# cross-repo memo 2026-08-10-example-retrieval-repo-em-close-out-stamps-implemented-
# without-reading-the-ac-table.md)
# ---------------------------------------------------------------------------


def test_override_reason_writes_canonical_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.session.core.resolve_session_id", lambda *_a, **_k: "override-sid")
    body = f"---\nstatus: draft\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(
        ["stamp-implemented", "--plan", str(p), "--override-reason", "PM ratified partial close per memo X"]
    )
    assert rc == 0
    text = p.read_text(encoding="utf-8")
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "status") == "implemented"
    assert read_fm_field_unquoted(split.fm_text, "status_override_by") == "override-sid"
    assert (
        read_fm_field_unquoted(split.fm_text, "status_override_reason")
        == "PM ratified partial close per memo X"
    )
    assert read_fm_field_unquoted(split.fm_text, "status_override_at") is not None
    out = capsys.readouterr().out
    assert "completeness verdict OVERRIDDEN" in out
    assert "override-sid" in out
    assert "PM ratified partial close per memo X" in out


def test_override_reason_still_refused_against_live_foreign_holder(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    plan_body = (
        '---\ntitle: "Peer plan"\nstatus: approved\n'
        'deliverable_id: "dlv-override-peer-abc123"\n---\n\n## Body\n'
    )
    handoff_body = (
        '---\ntitle: "Peer handoff"\nstatus: claimed\nkind: session-handoff\n'
        "deployment_state: in_flight\nclaimed_by: peer-sid-live\n"
        'deliverable_id: "dlv-override-peer-abc123"\n---\n\n## Body\n'
    )
    (tmp_path / "state" / "handoffs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    p = _write(tmp_path, "docs/plans/peer-plan.md", plan_body)
    _write(tmp_path, "state/handoffs/peer-handoff.md", handoff_body)

    monkeypatch.setattr(
        "coordinator_core.session.liveness.session_live", lambda sid, cwd=None: sid == "peer-sid-live"
    )
    monkeypatch.setattr("coordinator_core.session.core.resolve_session_id", lambda *_a, **_k: "closing-sid")

    rc = main(
        ["stamp-implemented", "--plan", str(p), "--override-reason", "trying to force it anyway"]
    )
    err = capsys.readouterr().err
    assert rc == 1
    assert "refusing to stamp implemented" in err
    text = p.read_text(encoding="utf-8")
    assert "status: approved" in text
    assert "status_override_by" not in text


def test_override_reason_required_non_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: draft\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p), "--override-reason", "   "])
    assert rc == 1
    err = capsys.readouterr().err
    assert "non-empty reason" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_implemented_without_override_flag_unchanged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: draft\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "OVERRIDDEN" not in captured.out
    text = p.read_text(encoding="utf-8")
    assert "status_override_by" not in text
    assert "status_override_reason" not in text
    assert "status_override_at" not in text
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "status") == "implemented"


def test_override_reason_ac_warning_still_fires(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = f"---\nstatus: draft\n---\n\n{_AC_OPEN_TABLE}"
    p = _write(tmp_path, "p.md", body)
    rc = main(
        ["stamp-implemented", "--plan", str(p), "--override-reason", "shipping partial on purpose"]
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "advisory AC cell(s) unticked" in err
    assert "not a gate" in err
    assert "WARNING" not in err
    assert "AC-2" in err


def test_stamp_superseded_rejects_override_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    successor = _write(tmp_path, "successor.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(
        [
            "stamp-superseded",
            "--plan",
            str(p),
            "--by",
            str(successor),
            "--override-reason",
            "n/a",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "does not accept --override-reason" in err


# ---------------------------------------------------------------------------
# Production-caller coverage for the terminal-state cascade (this session,
# 2026-08-10): `EndToEndSizingCascadeClosesTest` in coordinator/bin/tests/
# test_coordinator_doc_new_sizing_object_gate.py proves the cascade
# MECHANISM closes a cited sizing to `status: shipped`, but reaches it by
# fetching `deliverable.cascade_terminal`'s handler directly
# (`ipc_mod.get_op_handler(...)`) and calling it with a hand-built dict that
# explicitly names `target_kind: "sizing"`. Production never constructs that
# argument -- the only caller that fires this cascade off a real
# plan-implemented event is `_run_cascade` above, and it hands the handler
# exactly `{deliverable_id, source_kind: "plan", source_path}` with no
# `target_kind` at all, so the handler's own default applies
# (`deliverable_cascade.py`'s `_handler`: `target_kind_name = (...) or
# "handoff"`). This test enters through the real production entrypoint --
# `plan_status_transition.main(["stamp-implemented", ...])` -- rather than
# the handler directly, to prove (or disprove) that a cited sizing actually
# closes when a plan is stamped implemented for real. Both tests stay: the
# handler-level one is the faster signal if the cascade mechanism itself
# regresses; this one is the only one that would catch a caller-side
# regression (a renamed kwarg, a dropped `target_kind`, a typo'd
# `source_kind`) that leaves the mechanism itself intact but never reaches
# it from production.
# ---------------------------------------------------------------------------

def _load_doc_new_cli() -> ModuleType:
    """Load `coordinator/bin/coordinator-doc-new.py` as a module by file path --
    it is an extensionless polyglot entrypoint, not a `.py` module, so it
    cannot be imported normally. Mirrors the load idiom in
    `coordinator/bin/tests/test_coordinator_doc_new_sizing_object_gate.py`'s
    own `_load_cli_module`.
    """
    import importlib.machinery
    import importlib.util

    repo_root = Path(__file__).resolve().parents[3]
    cli_path = repo_root / "coordinator" / "bin" / "coordinator-doc-new.py"
    loader = importlib.machinery.SourceFileLoader(
        "plan_status_transition_test_doc_new_cli", str(cli_path)
    )
    spec = importlib.util.spec_from_loader(
        "plan_status_transition_test_doc_new_cli", loader
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


@pytest.mark.real_home
def test_stamp_implemented_closes_cited_sizing_through_production_caller(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Flip a plan through `_stamp_implemented`'s own production call to
    `_run_cascade` (never a hand-built handler-dict) and assert the sizing it
    cites reaches `status: shipped` with its `plan` FK written -- the same
    assertion `EndToEndSizingCascadeClosesTest` makes, but entered through
    the caller production code actually uses. See the block comment above
    for why this is a distinct, non-redundant leg of coverage.

    Negative-spec: `EndToEndSizingCascadeClosesTest` passing is NOT evidence
    that production closes a sizing. It supplies `target_kind: 'sizing'`
    itself, a shape production never sends, so it proves the cascade
    mechanism works while saying nothing about whether anything reaches it.

    ``real_home`` (2026-08-20): `_load_doc_new_cli()`'s production caller
    mints `deliverable_id` by shelling out to `mint-deliverable-id.py`,
    which resolves `AGENT_KLABAUTER_ROOT` via the real `~/.coordinator-claude-
    settings` pointer file (`cc_invoke._resolve_agent_klabauter_root`). The suite's
    autouse `_quarantine_real_home` fixture (coordinator_core/conftest.py)
    redirects `HOME`/`USERPROFILE` to a throwaway dir with no such pointer,
    so the mint subprocess fails closed and `_mint_deliverable_id_from_title`
    silently degrades to `None` — this test needs the real, machine-
    registered root to reach the mint helper it is actually exercising, and
    is read-only against it (only tmp_path is written), so it qualifies for
    the documented opt-out.
    """
    import yaml

    doc_new = _load_doc_new_cli()

    # `_scaffold_sizing` itself never mints -- the CLI's `main()` resolves
    # `deliverable_id` (via `_mint_deliverable_id_from_title`) BEFORE calling
    # it, per the CLI's own `--type sizing-object` dispatch. Mirrored here
    # rather than invoking `main()`/a subprocess, since only the scaffold
    # shape (not the CLI's arg-parsing) is under test.
    minted_id = doc_new._mint_deliverable_id_from_title(
        "E2E production-caller sizing", "sizing-object"
    )
    assert minted_id

    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing_content = doc_new._scaffold_sizing(
        title="E2E production-caller sizing", deliverable_id=minted_id
    )
    sizing_out = _write(tmp_path, "state/sizings/2026-08-10-e2e.yaml", sizing_content)
    sizing_doc = yaml.safe_load(sizing_out.read_text(encoding="utf-8"))
    deliverable_id = sizing_doc["deliverable_id"]
    assert deliverable_id

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    plan_relpath = "docs/plans/2026-08-10-e2e-plan.md"
    plan_content = doc_new._scaffold_plan(
        title="E2E production-caller plan",
        branch="work-e2e",
        author="test",
        deliverable_id=deliverable_id,
        sizing_object="state/sizings/2026-08-10-e2e.yaml",
    )
    # The scaffold's exit-criterion link is a placeholder the stamp refuses;
    # a real plan links it to the sizing it cites.
    placeholder = '"<REPLACE: state/sizings/<file>.yaml | <goal_id>#kr-<kr-id> — a LINK>"'
    assert placeholder in plan_content
    plan_content = plan_content.replace(placeholder, '"state/sizings/2026-08-10-e2e.yaml"')
    # A scaffold created today is a review-stamp SUBJECT plan; the gate is not
    # under test here, so date the plan before the review_stamp cutoff.
    plan_content = re.sub(
        r"^created: .*$", "created: 2026-08-10", plan_content, count=1, flags=re.MULTILINE
    )
    plan_path = _write(tmp_path, plan_relpath, plan_content)

    # Mirrors the CLI's own `--type plan --sizing-object ...` reverse-edge
    # write (C4, `_mutate_sizing_reverse_edge`): a real citing-plan creation
    # bumps the sizing to `status: routed` at plan-creation time, putting it
    # in the cascade's live set BEFORE the plan is ever stamped implemented.
    # `_scaffold_plan` alone (called directly above, not through `main()`)
    # never performs that reverse-edge write, so it is reproduced here --
    # this is test SETUP mirroring production shape, not an assertion.
    sizing_out.write_text(
        doc_new._mutate_sizing_reverse_edge(sizing_out.read_text(encoding="utf-8"), plan_relpath),
        encoding="utf-8",
    )

    rc = main(["stamp-implemented", "--plan", str(plan_path)])
    out, err = capsys.readouterr()
    assert rc == 0, (out, err)

    after = yaml.safe_load(sizing_out.read_text(encoding="utf-8"))
    assert after["status"] == "shipped", (
        f"sizing never closed through the production caller -- got "
        f"status={after.get('status')!r}. stderr: {err!r}"
    )
    assert after["plan"] == plan_relpath


def test_no_head_plan_flips_on_disk_and_skips_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A git repo with ZERO commits -- HEAD does not resolve at all. Distinct
    # from the untracked-but-HEAD-exists case above: `commit_authored_content`
    # would hit `git rev-parse HEAD` failure ("ambiguous argument 'HEAD'")
    # before ever reaching its own tracked-in-HEAD refusal.
    import os

    env = {**os.environ, **_GIT_ENV_KEYS}
    git_setup.run(["git", "init"], cwd=str(tmp_path), capture_output=True, env=env, timeout=15, **no_console_creationflags())
    git_setup.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    p = tmp_path / "p.md"
    p.write_text("---\nstatus: draft\n---\n\nBody.\n", encoding="utf-8")

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert p.read_text(encoding="utf-8") == "---\nstatus: implemented\n---\n\nBody.\n"
    err = capsys.readouterr().err
    assert "HEAD does not resolve" in err
    assert "left uncommitted" in err


# ---------------------------------------------------------------------------
# C1 (archive/specs/2026-08/2026-08-14-cascade-ship-evidence-and-write-durability.md at 89e588c7e5^):
# the plan trigger stops handing the cascade its own caller's flip commit as
# ship evidence -- end-to-end through the real production caller
# (`main(["stamp-implemented", ...])`), which is the only place the incident
# this plan closes is actually reachable: `_commit_plan_flip` commits the
# plan document immediately BEFORE `_run_cascade` fires, so `source_path` on
# this trigger really is the caller's own just-made bookkeeping commit.
# ---------------------------------------------------------------------------


def test_ac1_plan_trigger_never_stamps_own_flip_commit_as_shipped_in_e2e(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1, end-to-end: a governing handoff's `shipped_in` must never resolve
    to the plan's own flip commit (`_commit_plan_flip`'s write, made
    immediately before the cascade fires) -- it must come from the handoff's
    own scope-derived evidence instead. Regression scenario: the flip commit
    is real, committed, and (via `resolve_source_ship_sha`'s own contract)
    would have resolved cleanly as `source_path`'s newest non-mechanical
    toucher had Position 1 run unconditionally on this trigger.
    """
    import os

    session_id = "88888888-8888-8888-8888-888888888888"
    monkeypatch.setenv("CLAUDE_SESSION_ID", session_id)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    env = {**os.environ, **_GIT_ENV_KEYS}

    _ensure_git_repo(tmp_path)

    # Genuine ship evidence: a scope file, committed with a Session-Id
    # trailer so the scope-derived stamp clears the ownership guard.
    feature = tmp_path / "feature.txt"
    feature.write_text("feature body\n", encoding="utf-8")
    git_setup.run(
        ["git", "add", "--", "feature.txt"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "commit", "-m", f"implement the feature this handoff scopes\n\nSession-Id: {session_id}"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15,
        **no_console_creationflags(),
    )
    feature_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15, text=True,
        **no_console_creationflags(),
    ).stdout.strip()

    deliverable_id = "dlv-ac1-e2e-000000"
    (tmp_path / "state" / "handoffs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    handoff = _write(
        tmp_path,
        "state/handoffs/20260101-h.md",
        (
            "---\n"
            'title: "AC1 e2e handoff"\n'
            "created: 2026-01-01\n"
            "branch: work/test/2026-01-01\n"
            "status: open\n"
            'predecessor: "none"\n'
            "deployment_state: ready_to_fire\n"
            f"deliverable_id: {deliverable_id}\n"
            "scope:\n"
            "  - feature.txt\n"
            "---\n\n# Handoff\n\nBody.\n"
        ),
    )

    plan = _write(
        tmp_path,
        "docs/plans/2026-01-01-ac1-e2e-plan.md",
        (
            "---\ntitle: AC1 e2e plan\nstatus: draft\n"
            f"deliverable_id: {deliverable_id}\n---\n\nBody.\n"
        ),
    )

    rc = main(["stamp-implemented", "--plan", str(plan)])
    out, err = capsys.readouterr()
    assert rc == 0, (out, err)

    # The flip commit `_commit_plan_flip` just made -- HEAD at this point,
    # since the cascade itself (C2, a separate chunk) does not yet commit
    # its own write.
    flip_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path), capture_output=True, env=env, timeout=15, text=True,
        **no_console_creationflags(),
    ).stdout.strip()
    assert flip_sha != feature_sha

    split = split_frontmatter(handoff.read_text(encoding="utf-8"))
    assert split is not None
    shipped_in = read_fm_field_unquoted(split.fm_text, "shipped_in")
    assert shipped_in is not None
    assert shipped_in != flip_sha[:8]
    assert shipped_in == feature_sha[:8]


def test_ac3_plan_trigger_no_scope_derived_evidence_falls_back_to_the_stamp_commit_e2e(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """When the governing handoff's own `scope:` resolves no commit, the plan's own
    `implemented` stamp commit lands as `shipped_in` (kind ship-commit)."""
    deliverable_id = "dlv-ac3-e2e-000000"
    (tmp_path / "state" / "handoffs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    handoff = _write(
        tmp_path,
        "state/handoffs/20260101-h.md",
        (
            "---\n"
            'title: "AC3 e2e handoff"\n'
            "created: 2026-01-01\n"
            "branch: work/test/2026-01-01\n"
            "status: open\n"
            'predecessor: "none"\n'
            "deployment_state: ready_to_fire\n"
            f"deliverable_id: {deliverable_id}\n"
            "scope:\n"
            "  - never-committed.txt\n"
            "---\n\n# Handoff\n\nBody.\n"
        ),
    )

    plan = _write(
        tmp_path,
        "docs/plans/2026-01-01-ac3-e2e-plan.md",
        (
            "---\ntitle: AC3 e2e plan\nstatus: draft\n"
            f"deliverable_id: {deliverable_id}\n---\n\nBody.\n"
        ),
    )

    rc = main(["stamp-implemented", "--plan", str(plan)])
    out, err = capsys.readouterr()
    assert rc == 0, (out, err)
    stamp_sha = subprocess.run(
        ["git", "log", "-1", "--format=%H", "--grep", "-> implemented"],
        cwd=str(tmp_path), capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()

    split = split_frontmatter(handoff.read_text(encoding="utf-8"))
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "shipped_in") == stamp_sha[:8]
    assert read_fm_field_unquoted(split.fm_text, "shipped_in_kind") == "ship-commit"
    assert read_fm_field_unquoted(split.fm_text, "deployment_state") == "shipped"


# ---------------------------------------------------------------------------
# stamp-reopened (implemented -> landed, 2026-08-16, PM-authorized directly)
# ---------------------------------------------------------------------------

_OPEN_SPINE_FENCE = (
    "## Tasks\n\n"
    "```yaml plan-tasks\n"
    "- id: C1\n"
    "  title: First\n"
    "  change_kind: code-edit\n"
    "  surface: foo.py\n"
    "  disposition: open\n"
    "```\n\n"
)

_CLOSED_SPINE_FENCE = (
    "## Tasks\n\n"
    "```yaml plan-tasks\n"
    "- id: C1\n"
    "  title: First\n"
    "  change_kind: code-edit\n"
    "  surface: foo.py\n"
    "  disposition: coded\n"
    "```\n\n"
)


def test_stamp_reopened_happy_path(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.session.core.resolve_session_id", lambda *_a, **_k: "reopen-sid")
    body = f"---\ntitle: T\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", body)
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "spine still has C1 open"])
    assert rc == 0
    out = capsys.readouterr().out
    assert 'status "implemented" → landed' in out
    assert "reopen-sid" in out
    assert "spine still has C1 open" in out
    text = p.read_text(encoding="utf-8")
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "status") == "landed"
    assert read_fm_field_unquoted(split.fm_text, "reopened_by") == "reopen-sid"
    assert read_fm_field_unquoted(split.fm_text, "reopened_reason") == "spine still has C1 open"
    assert read_fm_field_unquoted(split.fm_text, "reopened_at") is not None


def test_stamp_reopened_refuses_without_open_spine_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = f"---\ntitle: T\nstatus: implemented\n---\n\n{_CLOSED_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "caller thinks it's wrong"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "no open row" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_reopened_refuses_when_no_spine_fence_at_all(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\ntitle: T\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "caller thinks it's wrong"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "no open row" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_reopened_refuses_non_implemented_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = f"---\ntitle: T\nstatus: draft\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "not implemented anyway"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "not \"implemented\"" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_reopened_requires_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = f"---\ntitle: T\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-reopened", "--plan", str(p)])
    assert rc == 1
    assert "requires --reason" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_reopened_rejects_blank_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = f"---\ntitle: T\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "   "])
    assert rc == 1
    assert "requires --reason" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_reopened_reports_cascade_inconsistency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    deliverable_id = "dlv-reopen-cascade-000001"
    (tmp_path / "state" / "handoffs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    _write(
        tmp_path,
        "state/handoffs/20260101-h.md",
        (
            "---\n"
            'title: "Advanced handoff"\n'
            "status: open\n"
            "deployment_state: ready_to_fire\n"
            f"deliverable_id: {deliverable_id}\n"
            "---\n\nBody.\n"
        ),
    )
    p = _write(
        tmp_path,
        "docs/plans/2026-01-01-plan.md",
        (
            "---\ntitle: T\nstatus: implemented\n"
            f"deliverable_id: {deliverable_id}\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
        ),
    )
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "spine still has C1 open"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "governs this plan" in err
    assert "ready_to_fire" in err
    # advisory only — the handoff itself is never touched
    handoff_text = (tmp_path / "state" / "handoffs" / "20260101-h.md").read_text(encoding="utf-8")
    assert "deployment_state: ready_to_fire" in handoff_text


def test_stamp_implemented_rejects_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: draft\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-implemented", "--plan", str(p), "--reason", "nope"])
    assert rc == 1
    assert "does not accept --reason" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_superseded_rejects_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: draft\n---\n\nBody.\n")
    successor = _write(tmp_path, "successor.md", "---\nstatus: draft\n---\n\nBody.\n")
    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor), "--reason", "nope"])
    assert rc == 1
    assert "does not accept --reason" in capsys.readouterr().err


def test_stamp_reopened_rejects_by_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", f"---\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n")
    rc = main(["stamp-reopened", "--plan", str(p), "--reason", "x", "--by", "some-plan.md"])
    assert rc == 1
    assert "does not accept --by" in capsys.readouterr().err


def test_stamp_reopened_rejects_override_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", f"---\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n")
    rc = main(
        ["stamp-reopened", "--plan", str(p), "--reason", "x", "--override-reason", "y"]
    )
    assert rc == 1
    assert "does not accept --override-reason" in capsys.readouterr().err


def test_unknown_verb_message_lists_stamp_reopened(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["bogus-verb"])
    assert rc == 1
    assert "stamp-reopened" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# stamp-review-verified — the C6a attest write (docs/plans/2026-08-20-
# the-rungs-get-writers.md, AC13-14)
# ---------------------------------------------------------------------------

def test_stamp_review_verified_happy_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\ntitle: T\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    findings = "state/review-trail/findings/2026-08-20-p-review.md"
    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", findings])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"review verified by" in out
    assert f"findings: {findings}" in out
    text = p.read_text(encoding="utf-8")
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "review_verified_findings") == findings
    assert read_fm_field_unquoted(split.fm_text, "review_verified_by")
    assert read_fm_field_unquoted(split.fm_text, "review_verified_at")
    # on-disk order: status -> review_verified_by -> review_verified_findings -> review_verified_at
    by_idx = text.index("review_verified_by")
    findings_idx = text.index("review_verified_findings")
    at_idx = text.index("review_verified_at")
    assert text.index("status:") < by_idx < findings_idx < at_idx


def test_stamp_review_verified_rerun_same_findings_is_byte_identical_noop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    findings = "state/review-trail/findings/2026-08-20-p-review.md"
    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", findings])
    assert rc == 0
    capsys.readouterr()
    first_text = p.read_text(encoding="utf-8")

    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", findings])
    assert rc == 0
    out = capsys.readouterr().out
    assert "already carries review_verified_findings" in out
    assert p.read_text(encoding="utf-8") == first_text


def test_stamp_review_verified_second_review_new_findings_writes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    first_findings = "state/review-trail/findings/2026-08-20-p-review.md"
    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", first_findings])
    assert rc == 0
    capsys.readouterr()
    first_text = p.read_text(encoding="utf-8")

    second_findings = "state/review-trail/findings/2026-08-21-p-review-2.md"
    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", second_findings])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"findings: {second_findings}" in out
    text = p.read_text(encoding="utf-8")
    assert text != first_text
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field_unquoted(split.fm_text, "review_verified_findings") == second_findings


def test_stamp_review_verified_refuses_non_implemented_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: draft\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-review-verified", "--plan", str(p), "--findings", "state/review-trail/findings/x.md"])
    assert rc == 1
    err = capsys.readouterr().err
    assert 'is at status "draft", not "implemented"' in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_review_verified_missing_findings_fails_loud(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = "---\nstatus: implemented\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main(["stamp-review-verified", "--plan", str(p)])
    assert rc == 1
    assert "requires --findings" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_review_verified_missing_plan_fails_loud(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["stamp-review-verified", "--findings", "state/review-trail/findings/x.md"])
    assert rc == 1
    assert "requires --plan" in capsys.readouterr().err


def test_stamp_review_verified_rejects_by_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: implemented\n---\n\nBody.\n")
    rc = main(
        ["stamp-review-verified", "--plan", str(p), "--findings", "x.md", "--by", "nope.md"]
    )
    assert rc == 1
    assert "does not accept --by" in capsys.readouterr().err


def test_stamp_review_verified_rejects_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: implemented\n---\n\nBody.\n")
    rc = main(
        ["stamp-review-verified", "--plan", str(p), "--findings", "x.md", "--reason", "nope"]
    )
    assert rc == 1
    assert "does not accept --reason" in capsys.readouterr().err


def test_stamp_review_verified_rejects_override_reason_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: implemented\n---\n\nBody.\n")
    rc = main(
        [
            "stamp-review-verified", "--plan", str(p), "--findings", "x.md",
            "--override-reason", "nope",
        ]
    )
    assert rc == 1
    assert "does not accept --override-reason" in capsys.readouterr().err


def test_unknown_verb_message_lists_stamp_review_verified(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["bogus-verb"])
    assert rc == 1
    assert "stamp-review-verified" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# C1 primitives -- direct unit coverage
# (docs/plans/2026-08-20-the-rungs-get-writers.md)
#
# C1 extracted these two primitives but deliberately did NOT re-express the
# three pre-existing verbs on them, so every characterization test above
# exercises the OLD inline copies and reaches neither primitive. Without
# these cases the extraction ships uncovered -- the precise failure mode C1's
# own body names: adding an untested behaviour to a verb that lacks it reds
# nothing, because nothing tests its absence.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("draft", "draft"),
        ('"draft"', "draft"),
        ("'draft'", "draft"),
        ("executing  # authorized 2026-08-20", "executing"),
    ],
)
def test_read_and_normalize_status_strips_and_unquotes(raw, expected) -> None:
    fm = "title: T\nstatus: " + raw + "\nowner: x\n"
    assert _read_and_normalize_status(fm, "p.md") == expected


@pytest.mark.parametrize(
    "fm",
    [
        "title: T\nowner: x\n",
        "title: T\nstatus: #note\n",
    ],
)
def test_read_and_normalize_status_absent_or_comment_only_aborts(fm) -> None:
    from coordinator_core.locked_write import MutateAbort

    with pytest.raises(MutateAbort) as exc:
        _read_and_normalize_status(fm, "p.md")
    assert 'no "status" field found' in exc.value.args[0]


def test_read_and_normalize_status_quoted_plus_trailing_comment_fails_loud() -> None:
    """The edge case the primitive exists to keep fail-loud rather than guess."""
    from coordinator_core.locked_write import MutateAbort

    fm = 'title: T\nstatus: "draft"  # note\n'
    with pytest.raises(MutateAbort) as exc:
        _read_and_normalize_status(fm, "p.md")
    assert "quoted-scalar-plus-trailing-comment" in exc.value.args[0]


def test_read_and_normalize_status_hash_inside_quotes_is_not_stripped() -> None:
    assert _read_and_normalize_status('status: "a#b"\n', "p.md") == "a#b"


def test_resolve_worktree_root_accepts_any_path_inside_the_worktree(tmp_path: Path) -> None:
    """Containment is against the WHOLE worktree, not `docs/plans/` specifically.

    Deliberate, and documented at this module's own "Path containment" note: a
    plan reachable outside `docs/plans/` is still inside the repo, so the guard
    does not narrow to that directory. Pinned here so a later "tidy-up" that
    narrows it has to argue with a test rather than with a comment.
    """
    _ensure_git_repo(tmp_path)
    stray = tmp_path / "not-under-docs-plans.md"
    stray.write_text("---\nstatus: draft\n---\n", encoding="utf-8")
    root, _common, refusal = _resolve_worktree_root_and_check_containment(
        stray, str(stray)
    )
    assert refusal is None
    assert root is not None


def test_resolve_worktree_root_returns_the_resolved_root_and_common_dir(tmp_path: Path) -> None:
    """The resolution half of the primitive: a real repo resolves to itself."""
    _ensure_git_repo(tmp_path)
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    p = plans / "p.md"
    p.write_text("---\nstatus: draft\n---\n", encoding="utf-8")
    root, common, refusal = _resolve_worktree_root_and_check_containment(p, str(p))
    assert refusal is None
    assert root is not None
    assert common is not None
    assert (root / ".git").exists()


# ---------------------------------------------------------------------------
# C2 -- the three rung-advance verbs (AC1-AC7)
# (docs/plans/2026-08-20-the-rungs-get-writers.md)
# ---------------------------------------------------------------------------

_RUNG_VERBS = [
    ("stamp-reviewed", "reviewed"),
    ("stamp-approved", "approved"),
    ("stamp-executing", "executing"),
]


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
def test_rung_verb_flips_draft_to_target(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target) -> None:
    """AC1: each verb round-trips a plan through its flip."""
    p = _write(
        tmp_path, "p.md", "---\ntitle: T\nstatus: draft\nowner: x\n---\n\nBody.\n"
    )
    rc = main([verb, "--plan", str(p)])
    assert rc == 0
    assert f'status "draft" → {target}' in capsys.readouterr().out
    expected = "---\ntitle: T\nstatus: " + target + "\nowner: x\n---\n\nBody.\n"
    if target == "approved":
        from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

        expected = stamp_approved_body_sha(expected)
        assert "approved_body_sha: " in expected
    assert p.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
@pytest.mark.parametrize(
    "frozen", ["implemented", "superseded", "abandoned", "deferred"]
)
def test_rung_verb_refuses_frozen_source(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target, frozen) -> None:
    """AC2: a frozen source refuses non-zero, with the status named."""
    original = "---\nstatus: " + frozen + "\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 1
    err = capsys.readouterr().err
    assert frozen in err
    assert "refuses" in err
    assert p.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
def test_rung_verb_rejects_override_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target) -> None:
    """AC3: none of the three assert completeness, so none may override one."""
    original = "---\nstatus: draft\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p), "--override-reason", "because"])
    assert rc == 1
    assert "does not accept --override-reason" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "verb,target,source",
    [
        ("stamp-reviewed", "reviewed", "reviewed"),
        ("stamp-reviewed", "reviewed", "approved"),
        ("stamp-reviewed", "reviewed", "executing"),
        ("stamp-approved", "approved", "executing"),
        ("stamp-executing", "executing", "executing"),
    ],
)
def test_rung_verb_at_or_past_target_is_byte_identical_no_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target, source
) -> None:
    """AC4: at-or-past the target rung is an rc-0 no-op that WRITES NOTHING.

    Asserts byte-identity and an unchanged mtime, not merely the exit code --
    an rc-0 that rewrote identical bytes would still be a write.
    """
    original = "---\nstatus: " + source + "\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    before_mtime = p.stat().st_mtime_ns
    rc = main([verb, "--plan", str(p)])
    assert rc == 0
    assert "already at or past" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original
    assert p.stat().st_mtime_ns == before_mtime


def test_stamp_approved_on_approved_plan_with_stamp_is_byte_identical_no_op(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

    original = stamp_approved_body_sha("---\nstatus: approved\n---\n\nBody.\n")
    p = _write(tmp_path, "p.md", original)
    before_mtime = p.stat().st_mtime_ns
    assert main(["stamp-approved", "--plan", str(p)]) == 0
    assert "already at or past" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original
    assert p.stat().st_mtime_ns == before_mtime


def test_stamp_approved_stamps_an_approved_plan_whose_body_sha_is_absent(tmp_path: Path) -> None:
    from coordinator_core.frontmatter.primitives import APPROVED_BODY_OK, check_approved_body

    p = _write(tmp_path, "p.md", "---\nstatus: approved\n---\n\nBody.\n")
    assert main(["stamp-approved", "--plan", str(p)]) == 0
    text = p.read_text(encoding="utf-8")
    assert check_approved_body(text)[0] == APPROVED_BODY_OK
    log = subprocess.run(
        ["git", "log", "-1", "--format=%s", "--", "p.md"], cwd=str(tmp_path),
        capture_output=True, text=True, timeout=15, **no_console_creationflags(),
    )
    assert "stamp status" in log.stdout


def test_stamp_approved_never_repairs_an_executing_plan_without_a_stamp(tmp_path: Path) -> None:
    original = "---\nstatus: executing\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    assert main(["stamp-approved", "--plan", str(p)]) == 0
    assert p.read_text(encoding="utf-8") == original


def test_stamp_approved_leaves_a_present_but_different_stamp_alone(tmp_path: Path) -> None:
    from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

    stamped = stamp_approved_body_sha("---\nstatus: approved\n---\n\nBody.\n")
    original = stamped.replace("Body.", "Amended.")
    p = _write(tmp_path, "p.md", original)
    assert main(["stamp-approved", "--plan", str(p)]) == 0
    assert p.read_text(encoding="utf-8") == original


def _tracked_state(tmp_path):
    return subprocess.run(
        ["git", "status", "--porcelain", "--", "p.md"], cwd=str(tmp_path),
        capture_output=True, text=True, timeout=15, **no_console_creationflags(),
    ).stdout.strip()


def test_stamp_approved_first_commits_an_untracked_plan(tmp_path: Path) -> None:
    from coordinator_core.frontmatter.primitives import APPROVED_BODY_OK, check_approved_body

    _ensure_git_repo(tmp_path)
    p = tmp_path / "p.md"
    p.write_text("---\nstatus: reviewed\ndeliverable_id: d-1\n---\n\nBody.\n", encoding="utf-8")
    assert main(["stamp-approved", "--plan", str(p)]) == 0
    assert check_approved_body(p.read_text(encoding="utf-8"))[0] == APPROVED_BODY_OK
    assert _tracked_state(tmp_path) == ""
    shown = subprocess.run(
        ["git", "show", "HEAD:p.md"], cwd=str(tmp_path), capture_output=True, text=True,
        timeout=15, **no_console_creationflags(),
    )
    assert shown.stdout == p.read_text(encoding="utf-8")


def test_stamp_reviewed_leaves_an_untracked_plan_uncommitted(tmp_path: Path) -> None:
    _ensure_git_repo(tmp_path)
    p = tmp_path / "p.md"
    p.write_text("---\nstatus: draft\n---\n\nBody.\n", encoding="utf-8")
    assert main(["stamp-reviewed", "--plan", str(p)]) == 0
    assert _tracked_state(tmp_path).startswith("??")


@pytest.mark.parametrize("verb", ["stamp-reviewed", "stamp-approved"])
def test_rung_verb_on_executing_plan_with_changed_body_refuses_naming_restamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb
) -> None:
    from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

    stamped = stamp_approved_body_sha("---\nstatus: executing\n---\n\nBody.\n")
    original = stamped.replace("Body.", "Amended body.")
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 1
    assert "review-exec-auth-stamp restamp" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_changed_body_message_names_restamp_only_when_executing() -> None:
    from coordinator_core.frontmatter.primitives import (
        check_approved_body,
        stamp_approved_body_sha,
    )

    base = stamp_approved_body_sha("---\nstatus: executing\n---\n\nBody.\n")
    msg = check_approved_body(base.replace("Body.", "New."))[1]
    assert "review-exec-auth-stamp restamp" in msg
    msg = check_approved_body(
        base.replace("executing", "approved").replace("Body.", "New.")
    )[1]
    assert "restamp" not in msg and "plan.reapprove_reviewed_body" in msg


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
def test_rung_verb_outside_flippable_aborts(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target) -> None:
    """AC5: a source outside _FLIPPABLE_STATUSES (and not frozen) aborts."""
    original = "---\nstatus: banana\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "unexpected current status" in err
    assert "banana" in err
    assert p.read_text(encoding="utf-8") == original


def test_stamp_executing_accepts_landed_as_reentry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """AC6: `landed` sits PAST `executing`, but is legitimate re-entry.

    The generic at-or-past rule would make this a no-op; leaving the plan at
    `landed` while executors run is the exact status lie this plan removes.
    """
    p = _write(tmp_path, "p.md", "---\nstatus: landed\n---\n\nBody.\n")
    rc = main(["stamp-executing", "--plan", str(p)])
    assert rc == 0
    assert 'status "landed" → executing' in capsys.readouterr().out
    assert "status: executing" in p.read_text(encoding="utf-8")


@pytest.mark.parametrize("verb,target", [("stamp-reviewed", "reviewed"), ("stamp-approved", "approved")])
def test_landed_is_not_reentry_for_the_other_two_verbs(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target) -> None:
    """AC6 negative: only stamp-executing special-cases `landed`."""
    original = "---\nstatus: landed\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 0
    assert "already at or past" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


def test_reopened_then_landed_then_executing_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6 end-to-end: the reopen re-park path re-enters at `executing`.

    `stamp-reopened` refuses a plan whose spine has no open row, so this uses
    the same open-spine fixture the reopen tests above do -- the realistic
    shape, since a plan with nothing open is not one anybody reopens.
    """
    monkeypatch.setattr(
        "coordinator_core.session.core.resolve_session_id", lambda *_a, **_k: "reopen-sid"
    )
    body = f"---\ntitle: T\nstatus: implemented\n---\n\n{_OPEN_SPINE_FENCE}Body.\n"
    p = _write(tmp_path, "p.md", body)
    assert main(["stamp-reopened", "--plan", str(p), "--reason", "C1 still open"]) == 0
    assert "status: landed" in p.read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["stamp-executing", "--plan", str(p)]) == 0
    assert "status: executing" in p.read_text(encoding="utf-8")


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
@pytest.mark.parametrize(
    "raw,flips",
    [
        ("draft", True),
        ('"draft"', True),
        ("'draft'", True),
        ("draft  # authorized 2026-08-20", True),
        ("#note", False),
    ],
)
def test_rung_verb_status_parsing_edge_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target, raw, flips
) -> None:
    """AC7: all four status-parsing edge cases survive on EVERY new verb.

    Parameterised across all three rather than spot-checked on one -- the
    triplication these verbs replaced is exactly how an edge case survives in
    one verb and is silently absent from another.
    """
    p = _write(tmp_path, "p.md", "---\nstatus: " + raw + "\n---\n\nBody.\n")
    rc = main([verb, "--plan", str(p)])
    if flips:
        assert rc == 0
        assert "status: " + target in p.read_text(encoding="utf-8")
    else:
        assert rc == 1
        assert 'no "status" field found' in capsys.readouterr().err


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
def test_rung_verb_absent_status_key_aborts(tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target) -> None:
    """AC7's fourth edge case -- frontmatter with NO ``status:`` key at
    all -- exercised per-verb through ``main()``.

    Deliberately its own test rather than another ``raw`` row on
    ``test_rung_verb_status_parsing_edge_cases``: that test substitutes
    ``raw`` into a template that always emits a ``status:`` line, so it can
    express an empty or comment-only VALUE but can never omit the key.

    Reviewer finding (2026-08-20): without this, AC7's "all four ... on
    EVERY new verb" claim rested on three cases per-verb plus a single
    primitive-level check of the fourth. ``_read_and_normalize_status``
    reaches absent-key and comment-only through two distinct branches whose
    abort text is only incidentally identical, so an edit to one and not the
    other would go uncaught per-verb.
    """
    original = "---\ntitle: T\nowner: x\n---\n\nBody.\n"
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 1
    assert 'no "status" field found' in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("verb,target", _RUNG_VERBS)
def test_rung_verb_quoted_status_with_trailing_comment_fails_loud(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb, target
) -> None:
    """AC7, fourth edge case: quoted scalar plus trailing comment, on each verb."""
    original = '---\nstatus: "draft"  # note\n---\n\nBody.\n'
    p = _write(tmp_path, "p.md", original)
    rc = main([verb, "--plan", str(p)])
    assert rc == 1
    assert "quoted-scalar-plus-trailing-comment" in capsys.readouterr().err
    assert p.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Archival occasion (C: "the archival op has no occasion" wiring) -- a
# successful terminal stamp archives that one plan (and its sidecars) in the
# same pass, via `_archive_stamped_plan` composing
# `ops.fleet.archive_plans.plan_sweep` + `ops.fleet._common.archive_and_commit`.
# ---------------------------------------------------------------------------


def test_stamp_implemented_archives_plan_and_sidecar_on_terminal_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-01-archive-me.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )
    sidecar = _write(
        tmp_path, "docs/plans/2026-08-01-archive-me.review.md",
        "---\ntitle: T review\nstatus: implemented\n---\n\nReview body.\n",
    )

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0

    assert not p.exists()
    assert not sidecar.exists()
    dest = tmp_path / "archive" / "specs" / "2026-08" / "2026-08-01-archive-me.md"
    dest_sidecar = tmp_path / "archive" / "specs" / "2026-08" / "2026-08-01-archive-me.review.md"
    assert dest.is_file()
    assert dest_sidecar.is_file()
    assert "status: implemented" in dest.read_text(encoding="utf-8")


def test_stamp_implemented_archives_untracked_fire_script_beside_plan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-01-fired.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )
    # Written by the emitter, never committed.
    script = tmp_path / "docs" / "plans" / "2026-08-01-fired.workflow.mjs"
    receipt = tmp_path / "docs" / "plans" / "2026-08-01-fired.workflow.mjs.emitted.json"
    script.write_text("export const meta = {}\n", encoding="utf-8")
    receipt.write_text("{}\n", encoding="utf-8")

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0

    dest_dir = tmp_path / "archive" / "specs" / "2026-08"
    assert (dest_dir / "2026-08-01-fired.md").is_file()
    assert (dest_dir / "2026-08-01-fired.workflow.mjs").is_file()
    assert (dest_dir / "2026-08-01-fired.workflow.mjs.emitted.json").is_file()
    assert not script.exists() and not receipt.exists()
    assert "untracked-at-head" not in capsys.readouterr().err


def test_stamp_implemented_archival_failure_leaves_stamp_intact_and_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from unittest.mock import patch

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-02-archive-fails.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )

    async def _raise(*_a, **_kw):
        raise RuntimeError("simulated archival commit failure")

    with patch(
        "coordinator_core.ops.fleet._common.archive_and_commit", side_effect=_raise,
    ):
        rc = main(["stamp-implemented", "--plan", str(p)])

    # The stamp itself is unaffected by an archival failure: exit code and the
    # on-disk status flip both stand, and the plan stays exactly where it was
    # (never undone, never hidden) -- only reported.
    assert rc == 0
    assert p.is_file()
    assert "status: implemented" in p.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert "the archival sweep failed" in err
    assert "simulated archival commit failure" in err


def test_stamp_implemented_no_op_on_already_terminal_plan_archives_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A plan already at a frozen/terminal status takes the no-op branch,
    # which returns before ever reaching the archival occasion -- a
    # non-terminal-transition call (nothing actually flipped this
    # invocation) moves nothing.
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-03-already-implemented.md",
        "---\ntitle: T\nstatus: implemented\n---\n\nBody.\n",
    )

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    assert "is terminal/deferred — no-op" in capsys.readouterr().out
    assert p.is_file()
    assert not (tmp_path / "archive" / "specs").exists()


def test_stamp_implemented_archives_despite_own_live_claim(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """example-store-repo-fb defect (2026-09-11, verified): the stamping session
    almost always still holds this plan's own execute-plan claim (claimed
    one directive earlier), so an unexempted plan_sweep read that as a
    foreign live holder and silently skipped archival on the common path.
    `_archive_stamped_plan` now resolves its own caller's session id and
    exempts exactly that claim — this reproduces that path end to end."""
    from unittest.mock import patch

    from coordinator_core.ops.fleet.archive_plans import plan_claim_dir

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-06-own-claim.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )
    claim_dir = plan_claim_dir(tmp_path / ".git", p)
    claim_dir.mkdir(parents=True, exist_ok=True)

    with patch(
        "coordinator_core.ops.fleet.archive_plans.cs_claim_holder_live", return_value=True,
    ), patch(
        "coordinator_core.session.core.attributable_session_id", return_value="closing-sid",
    ), patch(
        "coordinator_core.ops.fleet.archive_plans.claim_held_by_me",
        side_effect=lambda cdir, sid, cwd=None: sid == "closing-sid",
    ):
        rc = main(["stamp-implemented", "--plan", str(p)])

    assert rc == 0
    assert not p.exists()
    dest = tmp_path / "archive" / "specs" / "2026-08" / "2026-08-06-own-claim.md"
    assert dest.is_file()


def test_stamp_implemented_foreign_claim_skip_is_reported_not_silent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A DIFFERENT, live session's claim on the plan still blocks archival —
    and the skip is now surfaced on stderr (never a silent None), per the
    same defect report's second half."""
    from unittest.mock import patch

    from coordinator_core.ops.fleet.archive_plans import plan_claim_dir

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-07-foreign-claim.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )
    claim_dir = plan_claim_dir(tmp_path / ".git", p)
    claim_dir.mkdir(parents=True, exist_ok=True)

    with patch(
        "coordinator_core.ops.fleet.archive_plans.cs_claim_holder_live", return_value=True,
    ), patch(
        "coordinator_core.session.core.attributable_session_id", return_value="closing-sid",
    ), patch(
        "coordinator_core.ops.fleet.archive_plans.claim_held_by_me", return_value=False,
    ):
        rc = main(["stamp-implemented", "--plan", str(p)])

    assert rc == 0
    # The status flip and its commit still land -- only archival is skipped.
    assert p.is_file()
    assert "status: implemented" in p.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert "the archival sweep skipped it" in err
    assert "claim" in err.lower()


# ---------------------------------------------------------------------------
# C3 (docs/plans/2026-09-11-commit-scoped-refuses-a-foreign-staged-hunk.md):
# `_run_cascade` prints `commit_notice` beside `commit_error`, distinct
# framing (AC7).
# ---------------------------------------------------------------------------


def test_run_cascade_prints_commit_notice_with_distinct_framing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """AC7: a diverged-path cascade -- one whose follow-up commit landed but
    carried a non-empty `commit_notice` -- prints that text to stderr framed
    as `cascade commit note`, a distinct, non-failure word from the
    `cascade commit failed` framing `commit_error` uses. No `commit_error`
    key is present on this result, so `cascade commit failed` never prints.
    """
    import asyncio

    from coordinator_core.ops import deliverable_cascade as cascade_mod
    from coordinator_core.ops import plan_status_transition as pst

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(tmp_path, "docs/plans/2026-09-11-notice-test.md", "---\ntitle: T\nstatus: executing\n---\n\nBody.\n")

    def _fake_handler(params, repo_root=None):
        return {
            "exit_code": 0,
            "advanced": [{"path": "state/handoffs/x.md", "handoff_path": "state/handoffs/x.md"}],
            "refused": [],
            "commit_notice": "worktree edits to feature.txt were NOT included",
        }

    monkeypatch.setattr(cascade_mod, "cascade_terminal_sync", _fake_handler)

    rc = pst._run_cascade(str(p), "dlv-c3-cli-print-000")
    err = capsys.readouterr().err

    assert rc == 0
    assert "cascade commit note: worktree edits to feature.txt were NOT included" in err
    assert "cascade commit failed" not in err


def test_run_cascade_no_commit_notice_key_prints_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Absence: a result carrying no `commit_notice` key prints no
    `cascade commit note` line -- mirrors the pre-existing `commit_error`
    absence contract."""
    from coordinator_core.ops import deliverable_cascade as cascade_mod
    from coordinator_core.ops import plan_status_transition as pst

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(tmp_path, "docs/plans/2026-09-11-no-notice-test.md", "---\ntitle: T\nstatus: executing\n---\n\nBody.\n")

    def _fake_handler(params, repo_root=None):
        return {
            "exit_code": 0,
            "advanced": [{"path": "state/handoffs/x.md", "handoff_path": "state/handoffs/x.md"}],
            "refused": [],
        }

    monkeypatch.setattr(cascade_mod, "cascade_terminal_sync", _fake_handler)

    rc = pst._run_cascade(str(p), "dlv-c3-cli-print-001")
    err = capsys.readouterr().err

    assert rc == 0
    assert "cascade commit note" not in err


def test_stamp_superseded_archives_plan_on_terminal_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-08-04-superseded-me.md",
        "---\ntitle: T\nstatus: executing\n---\n\nBody.\n",
    )
    successor = _write(
        tmp_path, "docs/plans/2026-08-05-successor.md",
        "---\ntitle: Successor\nstatus: draft\n---\n\nBody.\n",
    )

    rc = main(["stamp-superseded", "--plan", str(p), "--by", str(successor)])
    assert rc == 0

    assert not p.exists()
    dest = tmp_path / "archive" / "specs" / "2026-08" / "2026-08-04-superseded-me.md"
    assert dest.is_file()
    assert "status: superseded" in dest.read_text(encoding="utf-8")


def test_stamp_implemented_refuses_subject_plan_with_no_review_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """MK1: a plan authorized strictly after review_stamp's cutoff (a SUBJECT
    plan) cannot reach `implemented` with no `review_stamp` on record."""
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-09-28-subject-no-stamp.md",
        "---\ntitle: T\nstatus: executing\n"
        "execution_authorized_at: '2026-12-01T00:00:00Z'\n---\n\nBody.\n",
    )

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "review-stamp" in err
    assert "status: implemented" not in p.read_text(encoding="utf-8")


def test_stamp_implemented_admits_subject_plan_with_valid_review_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """MK1: a subject plan carrying a valid `review_stamp` bound to an
    ancestor commit whose tree matches is admitted to `implemented`."""
    import subprocess as _sp

    from coordinator_core.ops import review_stamp as _rs

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = _write(
        tmp_path, "docs/plans/2026-09-28-subject-with-stamp.md",
        "---\ntitle: T\nstatus: executing\n"
        "execution_authorized_at: '2026-12-01T00:00:00Z'\n---\n\nBody.\n",
    )
    env = {**__import__("os").environ, **_GIT_ENV_KEYS}
    head_sha = _sp.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), capture_output=True, text=True,
        env=env, **no_console_creationflags(),
    ).stdout.strip()
    head_tree = _sp.run(
        ["git", "log", "-1", "--format=%T", head_sha], cwd=str(tmp_path), capture_output=True,
        text=True, env=env, **no_console_creationflags(),
    ).stdout.strip()

    stamp_block = (
        "review_stamp:\n"
        f"  terminal_commit_sha: {head_sha}\n"
        f"  terminal_tree_sha: {head_tree}\n"
    )
    text = p.read_text(encoding="utf-8")
    text = text.replace(
        "execution_authorized_at: '2026-12-01T00:00:00Z'\n",
        "execution_authorized_at: '2026-12-01T00:00:00Z'\n" + stamp_block,
    )
    p.write_text(text, encoding="utf-8")
    _track(tmp_path, p)

    reason = _rs.check(p, tmp_path, supersession=True)
    assert reason is None, reason

    rc = main(["stamp-implemented", "--plan", str(p)])
    assert rc == 0
    # The archival sweep relocates the plan on a real `implemented` flip
    # (see test_stamp_implemented_archives_plan_and_sidecar_on_terminal_stamp);
    # read wherever it landed rather than assuming it stayed in place.
    dest = tmp_path / "archive" / "specs" / "2026-09" / "2026-09-28-subject-with-stamp.md"
    landed = p if p.exists() else dest
    assert landed.exists(), f"plan not found at {p} or {dest}"
    assert "status: implemented" in landed.read_text(encoding="utf-8")


def test_ledger_met_without_no_commit_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "plan.md"
    p.write_text("---\nstatus: executing\n---\n\n# Plan\n", encoding="utf-8")
    assert main(["stamp-implemented", "--plan", str(p), "--ledger-met", "ledger-met: R1"]) == 1
    assert "--ledger-met requires" in capsys.readouterr().err
    assert "status: executing" in p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Plan-completion ledger hook in _commit_plan_flip
# ---------------------------------------------------------------------------

def _git(tmp_path: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(tmp_path), capture_output=True, text=True, timeout=15,
        **no_console_creationflags(),
    ).stdout.strip()


def _ledger_rows(tmp_path: Path) -> list:
    import json

    path = tmp_path / "state" / "plan-completions.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


_PLAN_WITH_SPINE = (
    "---\ntitle: T\nstatus: executing\n---\n\nBody.\n\n```yaml plan-tasks\n"
    "- id: C0\n  writes:\n    - src/a.py\n    - docs/b.md\n```\n"
)


def test_completed_flip_commits_a_ledger_row_with_flip_sha_and_blob(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", _PLAN_WITH_SPINE)
    assert main(["stamp-implemented", "--plan", str(p)]) == 0
    rows = _ledger_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["plan"] == "p.md" and row["status"] == "implemented"
    assert row["writes"] == ["src/a.py", "docs/b.md"]
    log = _git(tmp_path, "log", "--format=%H %s", "-n", "3").splitlines()
    ledger_commit, flip_commit = log[0], log[1]
    assert "record completion of p.md" in ledger_commit
    assert row["completing_sha"] == flip_commit.split()[0]
    assert row["plan_blob"] == _git(tmp_path, "rev-parse", f"{row['completing_sha']}:p.md")
    # the ledger row is committed, not left dirty
    assert _git(tmp_path, "status", "--porcelain", "--", "state/plan-completions.jsonl") == ""


def test_second_completion_appends_to_the_committed_ledger(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.md", _PLAN_WITH_SPINE)
    assert main(["stamp-implemented", "--plan", str(a)]) == 0
    b = _write(tmp_path, "b.md", _PLAN_WITH_SPINE)
    assert main(["stamp-implemented", "--plan", str(b)]) == 0
    assert [r["plan"] for r in _ledger_rows(tmp_path)] == ["a.md", "b.md"]
    assert _git(tmp_path, "status", "--porcelain", "--", "state/plan-completions.jsonl") == ""


def test_non_completed_flip_leaves_no_ledger_row(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: approved\n---\n\nBody.\n")
    assert main(["stamp-blocked", "--plan", str(p), "--reason", "waiting"]) == 0
    assert "status: blocked" in p.read_text(encoding="utf-8")
    assert _ledger_rows(tmp_path) == []


def test_ledger_failure_warns_and_never_fails_the_flip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = _write(tmp_path, "p.md", _PLAN_WITH_SPINE)
    # A directory at the ledger path makes append_row raise.
    (tmp_path / "state" / "plan-completions.jsonl").mkdir(parents=True)
    assert main(["stamp-implemented", "--plan", str(p)]) == 0
    assert "completion ledger skipped" in capsys.readouterr().err
    assert "status: implemented" in p.read_text(encoding="utf-8")


def test_stranded_flip_resume_appends_a_ledger_row(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", _PLAN_WITH_SPINE)
    # A prior run flipped on disk and never committed.
    p.write_text(_PLAN_WITH_SPINE.replace("status: executing", "status: implemented"), encoding="utf-8")
    assert main(["stamp-implemented", "--plan", str(p)]) == 0
    rows = _ledger_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["status"] == "implemented"
    assert rows[0]["plan_blob"] == _git(tmp_path, "rev-parse", f"{rows[0]['completing_sha']}:p.md")


def test_terminal_noop_leaves_no_ledger_row(tmp_path: Path) -> None:
    p = _write(tmp_path, "p.md", "---\nstatus: implemented\n---\n\nBody.\n")
    assert main(["stamp-implemented", "--plan", str(p)]) == 0
    assert _ledger_rows(tmp_path) == []
