"""
Tests for coordinator_core.ops.generate_exec_summary.

Mirrors the bash oracle's own test coverage (T1-T6) plus the Rule-5
meta-repo-quirk faithful-repro case (T7, this port's own coverage — the bash
oracle's behavior here was never independently unit-tested in bash, only
exercised implicitly).

Port of: generate-exec-summary.test.sh (DoE a2fe06f8, 2026-07-22)
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core import meta_repo_identity
from coordinator_core.testing import git_setup
from coordinator_core import state_root as state_root_mod
from coordinator_core.ops import generate_exec_summary as mod
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.session import record_homes
from pathlib import Path

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _git(repo: str, *args: str) -> None:
    git_setup.run(
        ["git", "-C", repo, *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@test.com",
             "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@test.com"},
        **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    (repo_dir / "docs").mkdir(parents=True)
    (repo_dir / "state").mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(repo_dir)], check=True, capture_output=True, **no_console_creationflags())

    readme = repo_dir / "README.md"
    readme.write_text(
        textwrap.dedent(
            """\
            # Test Project — A Sample Repo

            This is the lead paragraph describing what the project does.
            It spans a single paragraph of meaningful content.

            ## Other section
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(repo_dir)
    return repo_dir


def test_t1_check_flag_prints_without_writing(repo, capsys):
    target = repo / "docs" / "exec-summary.md"
    rc = mod.main(["--check"])
    out = capsys.readouterr().out

    # target is absent -- a real run would create it, so --check now fails
    # loud rather than silently reporting an always-green 0 (still previews
    # the would-be content to stdout without writing anything).
    assert rc == 1
    assert "kind: exec-summary" in out
    assert "Test Project" in out
    assert "<!-- BEGIN HAND: special -->" in out
    assert "<!-- BEGIN MANAGED: identity -->" in out
    assert not target.exists()


def test_t1b_check_flag_fresh_after_real_run_is_no_op(repo, capsys):
    target = repo / "docs" / "exec-summary.md"
    assert mod.main([]) == 0
    capsys.readouterr()

    rc = mod.main(["--check"])

    assert rc == 0
    assert not target.exists() or target.is_file()  # real file untouched by --check
    err = capsys.readouterr().err
    assert "up to date" in err


def test_t2_new_file_creation(repo):
    target = repo / "docs" / "exec-summary.md"
    rc = mod.main([])
    assert rc == 0

    content = target.read_text(encoding="utf-8")
    assert "<!-- BEGIN MANAGED: identity -->" in content
    assert "<!-- BEGIN HAND: special -->" in content
    assert "<!-- BEGIN MANAGED: progress -->" in content
    assert "This is the lead paragraph" in content


def test_t3_hand_block_preserved_verbatim_on_regen(repo):
    target = repo / "docs" / "exec-summary.md"
    mod.main([])

    sentinel = "MY_UNIQUE_SENTINEL_TEXT_7x9q"
    content = target.read_text(encoding="utf-8")
    content = content.replace(
        "<!-- BEGIN HAND: special -->",
        f"<!-- BEGIN HAND: special -->\n{sentinel}",
        1,
    )
    target.write_text(content, encoding="utf-8")

    rc = mod.main([])
    assert rc == 0
    assert sentinel in target.read_text(encoding="utf-8")


def test_identity_skips_leading_hero_comment_and_image(repo):
    """Fixture: agent-klabauter's own README.md (hero attribution comment plus
    `![agent-klabauter](assets/hero.jpg)` immediately after the H1) — the
    lead paragraph must be the real prose, not the comment/image lines."""
    readme = repo / "README.md"
    readme.write_text(
        textwrap.dedent(
            """\
            # agent-klabauter

            <!-- Hero art mirrored from example-store-repo; source: wallup.net. Third-party, rights reserved. -->
            ![agent-klabauter](assets/hero.jpg)

            **agent-klabauter is the control-plane engine for a fleet of repositories.** It exists to
            answer one question.

            ## Other section
            """
        ),
        encoding="utf-8",
    )

    target = repo / "docs" / "exec-summary.md"
    rc = mod.main([])
    assert rc == 0

    content = target.read_text(encoding="utf-8")
    assert "agent-klabauter is the control-plane engine" in content
    assert "Hero art mirrored" not in content
    assert "assets/hero.jpg" not in content


def test_extract_lead_paragraph_skips_leading_comment_image_and_badge():
    lines = [
        "# Title",
        "",
        "<!-- a hero comment -->",
        "![hero](assets/hero.jpg)",
        "[![build badge](https://img.shields.io/badge.svg)](https://ci.example.com)",
        "",
        "The real lead paragraph starts here.",
        "It has two lines.",
        "",
        "## Next section",
    ]
    assert mod._extract_lead_paragraph(lines) == (
        "The real lead paragraph starts here.\nIt has two lines."
    )


def test_extract_lead_paragraph_skips_multiline_html_comment():
    lines = [
        "# Title",
        "<!-- a hero comment",
        "   spanning multiple lines",
        "-->",
        "![hero](assets/hero.jpg)",
        "",
        "Real prose paragraph.",
    ]
    assert mod._extract_lead_paragraph(lines) == "Real prose paragraph."


def test_first_nonblank_after_h1_skips_leading_noise():
    lines = [
        "# Title",
        "<!-- hero comment -->",
        "![hero](assets/hero.jpg)",
        "",
        "First real line.",
    ]
    assert mod._first_nonblank_after_h1(lines) == "First real line."


def test_t4_managed_identity_refreshed_on_regen(repo):
    target = repo / "docs" / "exec-summary.md"
    mod.main([])
    mod.main([])
    assert "Test Project" in target.read_text(encoding="utf-8")


def test_t5_fail_loud_on_malformed_hand_fence(repo):
    target = repo / "docs" / "exec-summary.md"
    mod.main([])

    sentinel = "MY_UNIQUE_SENTINEL_TEXT_7x9q"
    content = target.read_text(encoding="utf-8")
    content = content.replace(
        "<!-- BEGIN HAND: special -->",
        f"<!-- BEGIN HAND: special -->\n{sentinel}",
        1,
    )
    content = content.replace("<!-- END HAND: special -->\n", "")
    target.write_text(content, encoding="utf-8")

    rc = mod.main([])
    assert rc != 0
    # File must NOT be overwritten — sentinel from before the corruption survives.
    assert sentinel in target.read_text(encoding="utf-8")


def test_t5b_hand_edit_inside_managed_fence_warns_and_still_regenerates(repo, capsys):
    """A hand-edit landing inside a `<!-- BEGIN MANAGED -->` fence (bold
    narrative with an inline citation, a shape `_derive_progress` never
    emits) must not be clobbered on the next regen with no trace it had ever
    been there. The overwrite is still correct (MANAGED sections are always
    refreshed), so this must warn, not refuse — rc stays 0 and the
    regenerated content replaces it, but the loss is now visible on stderr."""
    target = repo / "docs" / "exec-summary.md"
    mod.main([])

    content = target.read_text(encoding="utf-8")
    content = content.replace(
        "<!-- BEGIN MANAGED: progress -->\n",
        "<!-- BEGIN MANAGED: progress -->\n"
        "**Shipped the thing:** did narrative work *(narrative-synthesis.md thread 13)*\n",
        1,
    )
    target.write_text(content, encoding="utf-8")

    rc = mod.main([])
    err = capsys.readouterr().err

    assert rc == 0
    assert "MANAGED: progress" in err
    assert "hand-edited" in err
    assert "*(narrative-synthesis.md thread 13)*" not in target.read_text(encoding="utf-8")


def test_validate_managed_shape_is_silent_on_generator_producible_content(repo, capsys):
    """The paired negative case: ordinary regenerated content (bare bullet
    lines, no inline citation) must not trip the warning on a routine regen."""
    target = repo / "docs" / "exec-summary.md"
    mod.main([])
    capsys.readouterr()

    rc = mod.main([])
    err = capsys.readouterr().err

    assert rc == 0
    assert "hand-edited" not in err


def test_t6_git_log_fallback_when_no_week_changelog(repo):
    target = repo / "docs" / "exec-summary.md"
    _git(str(repo), "add", ".")
    _git(str(repo), "commit", "-q", "-m", "initial", "--allow-empty")

    target.unlink(missing_ok=True)
    rc = mod.main([])
    assert rc == 0

    content = target.read_text(encoding="utf-8")
    start = content.index("<!-- BEGIN MANAGED: progress -->")
    end = content.index("<!-- END MANAGED: progress -->")
    progress_section = content[start:end]
    assert progress_section.strip() != "<!-- BEGIN MANAGED: progress -->"


def test_t7_unknown_argument_exits_2(repo):
    rc = mod.main(["--bogus"])
    assert rc == 2


def test_t8_not_a_git_repo_exits_1(tmp_path, monkeypatch, capsys):
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    monkeypatch.chdir(non_repo)
    rc = mod.main([])
    assert rc == 1
    assert "not inside a git repository" in capsys.readouterr().err


def test_t9_state_root_rule5_meta_repo_error_faithfully_treated_as_false(repo, monkeypatch):
    """Faithful oracle-bug repro: bash `if coordinator_is_meta_repo ...` treats
    a resolution ERROR (rc=2) the same as "false" (rc=1) — see module docstring
    negative-spec. A raised MetaRepoResolutionError must fall through to the
    sibling-repo branch (repo_root/state), not propagate as a hard failure."""

    def _raise(*_args, **_kwargs):
        raise meta_repo_identity.MetaRepoResolutionError("boom")

    monkeypatch.setattr(meta_repo_identity, "is_meta_repo", _raise)

    result = mod._resolve_state_root(str(repo))
    assert result == os.path.join(str(repo), "state")


def test_t10_resolved_engine_class_refuses_write_loudly(repo, tmp_path, monkeypatch, capsys):
    """Spec backlink: commit 5dedf53b9 (state_root's published-mirror guard).

    When the meta-repo branch resolves via `coordinator_engine_root_with_class`
    to a `resolved-engine` class (a published agent-klabauter-style mirror,
    not a live working tree), the generator must refuse loudly rather than
    write agent-klabauter state into the mirror. Reuses
    `coordinator_core.state_root._agent_klabauter_state`'s own guard -- this test
    monkeypatches `coordinator_engine_root_with_class` as SEEN THROUGH
    `state_root`'s own import binding (not generate_exec_summary's), which is
    only reachable if the fix actually calls through that shared mechanism
    rather than a reimplemented copy.

    Patched under the name state_root imports it as: `848072a10` renamed it
    from `coordinator_agent_klabauter_root_with_class` and did not carry this stub or
    substrate's, so both sites died in setup on AttributeError rather than on
    anything they assert.
    """
    monkeypatch.setattr(meta_repo_identity, "is_meta_repo", lambda _root: True)

    mirror_root = str(tmp_path / "published-mirror-checkout")

    def _fake_with_class():
        return (mirror_root, "resolved-engine")

    monkeypatch.setattr(state_root_mod, "coordinator_engine_root_with_class", _fake_with_class)
    # `resolved-engine` alone does not refuse: _agent_klabauter_state first offers the
    # write to a registered live authoring tree and raises only when there is
    # none. Without this stub the redirect rung fires from the developer's own
    # machine-local config, the write succeeds legitimately, and this test goes
    # red precisely where the system is healthy — asserting an unconditional
    # refusal that stopped being the contract when the redirect rung landed.
    monkeypatch.setattr(state_root_mod, "_live_engine_source_root", lambda _root: None)

    rc = mod.main([])
    err = capsys.readouterr().err

    assert rc == 1
    assert "PUBLISHED engine mirror" in err
    assert not os.path.exists(os.path.join(mirror_root, "state"))
    assert not os.path.isfile(repo / "docs" / "exec-summary.md")


def test_t10b_resolved_engine_redirects_to_a_registered_live_tree(repo, tmp_path, monkeypatch):
    """The other rung of the published-mirror guard, and the one every
    developer box actually takes.

    Executing from the published mirror is not itself the fault the guard
    exists to prevent — writing state INTO the mirror is. When a live authoring
    tree is registered, redirecting the write there satisfies the guard, so
    rc is 0 legitimately. Pinning only the refusal branch (t10) left this one
    unpinned while making the suite red on healthy machines: exactly inverted.
    The load-bearing assertion is not the return code but that the mirror
    remains unwritten either way.
    """
    monkeypatch.setattr(meta_repo_identity, "is_meta_repo", lambda _root: True)

    mirror_root = str(tmp_path / "published-mirror-checkout")
    live_root = str(tmp_path / "live-agent-klabauter-checkout")
    os.makedirs(os.path.join(live_root, "state"), exist_ok=True)

    def _fake_with_class():
        return (mirror_root, "resolved-engine")

    monkeypatch.setattr(state_root_mod, "coordinator_engine_root_with_class", _fake_with_class)
    monkeypatch.setattr(state_root_mod, "_live_engine_source_root", lambda _root: live_root)

    rc = mod.main([])

    assert rc == 0
    assert not os.path.exists(os.path.join(mirror_root, "state"))


def test_t11_live_working_tree_class_unchanged_behavior(repo, tmp_path, monkeypatch):
    """Ordinary case: `live-working-tree` class behaves identically to the
    pre-fix class-less resolution -- the guard only intervenes on
    `resolved-engine`, never on a genuine working tree."""
    monkeypatch.setattr(meta_repo_identity, "is_meta_repo", lambda _root: True)

    live_root = str(tmp_path / "live-agent-klabauter-checkout")
    os.makedirs(live_root, exist_ok=True)

    def _fake_with_class():
        return (live_root, "live-working-tree")

    monkeypatch.setattr(state_root_mod, "coordinator_engine_root_with_class", _fake_with_class)

    result = mod._resolve_state_root(str(repo))
    assert result == os.path.join(live_root, "state")


def test_link_rewriting_prefixes_bare_repo_relative_targets():
    text = "See [docs](archive/foo.md) and [ext](https://example.com) and [anchor](#top)."
    rewritten = mod._rewrite_managed_links(text)
    assert "](../archive/foo.md)" in rewritten
    assert "](https://example.com)" in rewritten
    assert "](#top)" in rewritten


def test_link_rewriting_renormalizes_stray_relative_targets():
    """A target harvested verbatim from a nested source (e.g. an archived
    week-changelog's own `## Highlights` section) may already carry a `../`
    prefix computed for THAT source's own location, not for
    docs/exec-summary.md's. The prior skip-list left such targets untouched,
    producing a one-`../`-too-many defect (`../../archive/...`) — this must
    renormalize to the SAME output a bare target for the same file would
    produce."""
    text = "[a](../archive/foo.md)"
    rewritten = mod._rewrite_managed_links(text)
    assert rewritten == "[a](../archive/foo.md)"
    assert mod._rewrite_managed_links("[a](archive/foo.md)") == rewritten


def test_link_rewriting_does_not_double_prefix_stray_double_relative_target():
    text = "[source](../../archive/daily-summaries/2026-07-12-machine-b.md)"
    rewritten = mod._rewrite_managed_links(text)
    assert rewritten == "[source](../archive/daily-summaries/2026-07-12-machine-b.md)"


def test_rewritten_managed_links_resolve_on_disk_relative_to_output_dir(tmp_path):
    """AC: every emitted MANAGED-section link target must RESOLVE ON DISK
    relative to docs/exec-summary.md's own directory — not merely pin the
    current string output."""
    repo_dir = tmp_path / "diskrepo"
    (repo_dir / "docs").mkdir(parents=True)
    (repo_dir / "archive" / "daily-summaries").mkdir(parents=True)
    target_file = repo_dir / "archive" / "daily-summaries" / "2026-07-12-machine-b.md"
    target_file.write_text("hi", encoding="utf-8")

    for raw_target in (
        "archive/daily-summaries/2026-07-12-machine-b.md",
        "../archive/daily-summaries/2026-07-12-machine-b.md",
        "../../archive/daily-summaries/2026-07-12-machine-b.md",
    ):
        text = f"[source]({raw_target})"
        rewritten = mod._rewrite_managed_links(text)
        emitted_target = rewritten[len("[source]("):-1]
        out_dir = repo_dir / os.path.dirname(mod._EXEC_SUMMARY_OUT_PATH)
        resolved = os.path.normpath(str(out_dir / emitted_target))
        assert resolved == os.path.normpath(str(target_file))


def test_extract_section_stops_only_at_next_heading_not_blank_lines():
    text = "## Counters\nline1\n\nline2\n## Next\nline3\n"
    assert mod._extract_section(text, "## Counters") == "line1\nline2"


def test_extract_last_section_by_prefix_takes_the_newest_match():
    text = (
        "## Week of 2026-07-06\nold bullet\n"
        "## Week of 2026-07-13\nnewer bullet\n"
        "## Daily summaries backing this digest\nnot this\n"
    )
    assert mod._extract_last_section_by_prefix(text, "## Week of ") == "newer bullet"


def test_derive_progress_reads_week_of_grammar_when_no_highlights_heading(tmp_path):
    """Regression for the retired-heading defect (cross-repo/archive/
    2026-08-28-coordinator-content-repo-em-exec-summary-highlights-reader-greps-a-retired-heading.md):
    the pending-release writer moved to `## Week of <date>` sections with no
    `## Highlights` heading anywhere in the file. Before the fix,
    _extract_section("## Highlights") always returned "", so this prose was
    invisible and _derive_progress fell through to the raw git-log fallback
    every time — silently degrading the cockpit-facing Progress narrative.
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    # Dated relative to now: the freshness bound would reject a hardcoded past
    # date and send this through the git-log rung, testing nothing about grammar.
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    wc_archive = repo_dir / "archive" / "week-changelogs" / fresh
    wc_archive.mkdir(parents=True)
    (state_root / "week-changelog").mkdir(parents=True)

    (wc_archive / f"{fresh}-pending-release.md").write_text(
        f"# Pending Release — {fresh}\n\n"
        "## Week of 2026-07-20\n- Did the thing.\n\n"
        "## Week of 2026-07-27\n- Did the newer thing.\n\n"
        "## Daily summaries backing this digest\n- 2026-07-27.md\n",
        encoding="utf-8",
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "Did the newer thing." in result
    assert "Recent commits:" not in result


def test_derive_progress_rung1_selects_the_newest_week_changelog(tmp_path):
    """Rung 1 loops the week-changelog dir and `break`s on the first file
    carrying the highlights heading, so iteration order decides the answer.
    Ascending order takes the OLDEST file and, because the loop breaks, never
    reconsiders — pinning the Progress section to that file for as long as it
    exists. Live repos hold months of dated changelogs, so an ascending selector
    is a permanent freeze, not a one-week lag.

    Currently rung 1 cannot fire (no writer emits `## Highlights`), which is
    exactly why this guard matters: the defect is armed by whoever repairs the
    rung-1 grammar, in a commit that would otherwise look like a pure fix.
    """
    repo_dir = tmp_path / "repo"
    wc_dir = Path(record_homes.home_dir(str(repo_dir), "week-changelog"))
    wc_dir.mkdir(parents=True)

    # Both dates sit inside the freshness bound, so only iteration order — not
    # the staleness gate — decides which file is selected. Hardcoded dates age
    # out of the bound and route the test through the git-log rung.
    now = datetime.now(timezone.utc)
    older = (now - timedelta(days=10)).strftime("%Y-%m-%d")
    newer = now.strftime("%Y-%m-%d")
    (wc_dir / f"{older}.md").write_text(
        "## Highlights\n- The stale one.\n", encoding="utf-8"
    )
    (wc_dir / f"{newer}.md").write_text(
        "## Highlights\n- The current one.\n", encoding="utf-8"
    )

    result = mod._derive_progress(str(repo_dir / "state"), str(repo_dir))
    assert "The current one." in result
    assert "The stale one." not in result


def test_date_from_path_prefers_filename_then_parent_directory():
    from_filename = mod._date_from_path("a/2026-07-13/2026-07-14-pending-release.md")
    assert from_filename is not None and from_filename.day == 14

    from_parent = mod._date_from_path("a/2026-07-13/pending-release.md")
    assert from_parent is not None and from_parent.day == 13

    assert mod._date_from_path("a/archive/pending-release.md") is None


def test_is_stale_input_reads_the_authored_date_not_mtime(tmp_path):
    """The freshness bound must survive transport.

    Every input to _derive_progress arrives by git checkout, which stamps mtime
    at clone time. An mtime-based bound would therefore report a feed that
    stopped in July as minutes old on a fresh clone — vouching most confidently
    for precisely the frozen artifacts it exists to catch. The file written here
    has a brand-new mtime and a stale name; the stale name must win.
    """
    stale = tmp_path / "2026-01-05-pending-release.md"
    stale.write_text("## Highlights\n- old\n", encoding="utf-8")

    now = datetime(2026, 9, 4, tzinfo=timezone.utc)
    assert mod._is_stale_input(str(stale), now=now) is True

    undated = tmp_path / "pending-release.md"
    undated.write_text("## Highlights\n- undated\n", encoding="utf-8")
    assert mod._is_stale_input(str(undated), now=now) is False


def test_derive_progress_falls_through_to_git_log_when_prose_is_stale(tmp_path):
    """A stopped feed must lose to the git-log rung.

    Rungs 1 and 2 read files that can stop being written; rung 3 reads live
    history and is always current. Ordered purely by prose quality, a repo that
    wrote changelogs in July and stopped reports staler progress than one that
    never wrote any — and nothing in the output says so. The bound is what makes
    the last-resort rung reachable when the richer rungs have gone dead.
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)
    stale_day = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
    wc_archive = repo_dir / "archive" / "week-changelogs" / stale_day
    wc_archive.mkdir(parents=True)
    (wc_archive / f"{stale_day}-pending-release.md").write_text(
        f"## Week of {stale_day}\n- Frozen prose nobody has touched since.\n",
        encoding="utf-8",
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "Frozen prose nobody has touched since." not in result
    assert "Recent highlights:" not in result


def test_derive_progress_keeps_prose_inside_the_freshness_bound(tmp_path):
    """The bound must not empty a living feed — the paired half of the test above."""
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)
    recent_day = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    wc_archive = repo_dir / "archive" / "week-changelogs" / recent_day
    wc_archive.mkdir(parents=True)
    (wc_archive / f"{recent_day}-pending-release.md").write_text(
        f"## Week of {recent_day}\n- Shipped this week.\n",
        encoding="utf-8",
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "Shipped this week." in result


def test_rung2_reads_release_notes_not_only_week_changelogs(tmp_path):
    """Cutting a release must not be the act that freezes Progress.

    `/merging-to-main` Step 10 `git mv`s the pending-release accumulator into
    `archive/release-notes/` once a tag is cut, so a repo that ships regularly
    keeps its freshest Highlights there and nowhere else. A reader that globs
    only `archive/week-changelogs/` reports the healthiest repos as the most
    frozen ones. Ruling: both directories are doctrinal, read their union
    (coordinator-content-repo-em, 2026-09-04).
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    release_notes = repo_dir / "archive" / "release-notes"
    release_notes.mkdir(parents=True)
    (release_notes / f"{fresh}-pending-release.md").write_text(
        f"## Week of {fresh}\n- Shipped and tagged.\n", encoding="utf-8"
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "Shipped and tagged." in result
    assert "Recent commits:" not in result


def test_rung2_picks_by_authored_date_not_lexical_order(tmp_path):
    """Selection is by authored date, never list position.

    `release-notes` sorts before `week-changelogs`, so `sorted(...)[-1]` over a
    merged list always returns the week-changelogs entry regardless of which is
    newer — the post-merge copy is exactly the one it discards. The older file
    below also carries its date only on the parent directory, the shape a
    filename sort cannot see at all.
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)
    now = datetime.now(timezone.utc)
    newer = now.strftime("%Y-%m-%d")
    older = (now - timedelta(days=14)).strftime("%Y-%m-%d")

    release_notes = repo_dir / "archive" / "release-notes"
    release_notes.mkdir(parents=True)
    (release_notes / f"{newer}-pending-release.md").write_text(
        f"## Week of {newer}\n- The released one.\n", encoding="utf-8"
    )
    wc_archive = repo_dir / "archive" / "week-changelogs" / older
    wc_archive.mkdir(parents=True)
    (wc_archive / "pending-release.md").write_text(
        f"## Week of {older}\n- The superseded one.\n", encoding="utf-8"
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "The released one." in result
    assert "The superseded one." not in result


def test_rung2_date_tie_goes_to_release_notes(tmp_path):
    """Same date in both directories is the normal post-merge state — the
    accumulator was archived and then moved on the same day. The
    `release-notes/` copy is the one whose contents were actually released, so
    it wins the tie.
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    release_notes = repo_dir / "archive" / "release-notes"
    release_notes.mkdir(parents=True)
    (release_notes / f"{day}-pending-release.md").write_text(
        f"## Week of {day}\n- The post-merge copy.\n", encoding="utf-8"
    )
    wc_archive = repo_dir / "archive" / "week-changelogs" / day
    wc_archive.mkdir(parents=True)
    (wc_archive / f"{day}-pending-release.md").write_text(
        f"## Week of {day}\n- The pre-merge copy.\n", encoding="utf-8"
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "The post-merge copy." in result
    assert "The pre-merge copy." not in result


def test_trim_trailing_blank():
    assert mod._trim_trailing_blank("a\nb\n\n\n") == "a\nb"


def test_derive_project_title_falls_back_to_basename(tmp_path):
    repo_dir = tmp_path / "no-readme-repo"
    repo_dir.mkdir()
    assert mod._derive_project_title(str(repo_dir)) == "no-readme-repo"


@pytest.mark.parametrize("name", ["AGENTS.md", "CLAUDE.md"])
def test_title_and_identity_read_the_doctrine_file_when_no_readme(tmp_path, name):
    repo_dir = tmp_path / "doctrine-only"
    repo_dir.mkdir()
    (repo_dir / name).write_text("# Heading\n\nThe doctrine first line.\n", encoding="utf-8")
    assert mod._derive_project_title(str(repo_dir)) == "The doctrine first line."
    assert mod._derive_identity(str(repo_dir)) == "The doctrine first line."


def test_derive_project_title_cap_200_chars(tmp_path):
    repo_dir = tmp_path / "capped"
    repo_dir.mkdir()
    (repo_dir / "README.md").write_text("# " + ("x" * 250) + "\n", encoding="utf-8")
    result = mod._derive_project_title(str(repo_dir))
    assert len(result) == 200


def _write_pending_release(root, day, text):
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{day}-pending-release.md").write_text(
        f"## Week of {day}\n- {text}\n", encoding="utf-8"
    )


def test_rung2_reads_release_notes_not_only_week_changelogs(tmp_path):
    """Cutting a release must not freeze the Progress section.

    `/merging-to-main` Step 10 `git mv`s the accumulator from
    `archive/week-changelogs/` into `archive/release-notes/`, so a repo that
    ships regularly keeps its FRESHEST prose in the directory rung 2 used not
    to read — making the repos with the healthiest release cadence the ones
    whose tile froze.
    """
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)

    old = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
    new = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    _write_pending_release(repo_dir / "archive" / "week-changelogs" / old, old, "pre-release prose")
    _write_pending_release(repo_dir / "archive" / "release-notes", new, "post-release prose")

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "post-release prose" in result
    assert "pre-release prose" not in result


def test_rung2_picks_by_authored_date_not_list_position(tmp_path):
    """`sorted(...)[-1]` over the union is lexical across two directory
    prefixes, so `week-changelogs/` sorts after `release-notes/` regardless of
    date. Here the WEEK-CHANGELOGS copy is newer and must win despite its
    prefix sorting later being irrelevant — and despite its date living on the
    parent directory rather than the filename."""
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)

    old = (datetime.now(timezone.utc) - timedelta(days=9)).strftime("%Y-%m-%d")
    new = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    _write_pending_release(repo_dir / "archive" / "release-notes", old, "older released prose")
    # Date on the PARENT directory only, the shape week-rollover produces.
    wc = repo_dir / "archive" / "week-changelogs" / new
    wc.mkdir(parents=True)
    (wc / "pending-release.md").write_text(
        f"## Week of {new}\n- newer mid-cycle prose\n", encoding="utf-8"
    )

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "newer mid-cycle prose" in result
    assert "older released prose" not in result


def test_rung2_date_tie_prefers_release_notes(tmp_path):
    """Same date in both: the post-merge copy is the one actually released."""
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)

    day = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    _write_pending_release(repo_dir / "archive" / "week-changelogs" / day, day, "week-changelogs copy")
    _write_pending_release(repo_dir / "archive" / "release-notes", day, "release-notes copy")

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "release-notes copy" in result
    assert "week-changelogs copy" not in result


def test_rung2_staleness_bound_still_applies_to_the_union_winner(tmp_path):
    """Widening discovery must not smuggle stale prose back in: a
    release-notes copy beyond the bound still loses to the git-log rung."""
    repo_dir = tmp_path / "repo"
    state_root = repo_dir / "state"
    (state_root / "week-changelog").mkdir(parents=True)

    stale = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%d")
    _write_pending_release(repo_dir / "archive" / "release-notes", stale, "very old released prose")

    result = mod._derive_progress(str(state_root), str(repo_dir))
    assert "very old released prose" not in result
    assert "Recent highlights:" not in result
