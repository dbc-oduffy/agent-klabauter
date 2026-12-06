"""Unit tests for resolve_repo_name() and EmitContext.resolve() — C1 attribution reversal.

Verifies the per-repo-emission-cutover (2026-07-07) invariants on the context module:
  1. resolve_repo_name() resolves the emitting-repo slug from a fixture git remote.
  2. resolve_repo_name() returns ``local/<basename>`` when no parseable remote exists
     but repo_root IS a valid directory (air-gapped / local-only repos stay observable).
  3. resolve_repo_name() raises RuntimeError for an UNDERIVABLE repo_root (None or
     non-existent path) — the corruption/aliasing guard.
  4. EmitContext.resolve() succeeds (returns local/<basename>) when no remote exists.
  5. META_REPO_NAME_FALLBACK is NOT used as a runtime fallback (the constant's value is only
     reached by a repo whose real origin URL resolves to that slug).

No-rename gate note: uses positional constructor args throughout to keep the
coordinator_core/ grep-count for the state-root field identifier unchanged (value-only
edit — no rename permitted per-repo-emission-cutover gate spec).

Spec backlink: pln-per-repo-emission-cutover-un-h-03f05e § C1 / AC5
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from coordinator_core.ops.emit.context import (
    META_REPO_NAME_FALLBACK,
    EmitContext,
    _remote_url_to_slug,
    _resolve_git_branch,
    resolve_repo_name,
)

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


_FAKE_SHA = "a" * 40


def _make_ctx(repo_root: Path) -> EmitContext:
    return EmitContext(
        repo_root,
        repo_root,
        repo_root / "state",
        "test-branch",
        _FAKE_SHA,
        _FAKE_SHA[:8],
        "2026-07-07T00:00:00Z",
        "test-host",
        "dbc-oduffy/test-repo",
    )


class TestRemoteUrlToSlug:

    def test_ssh_form(self) -> None:
        assert _remote_url_to_slug("git@github.com:dbc-oduffy/.example-doctrine-mirror-repo.git") == "dbc-oduffy/.example-doctrine-mirror-repo"

    def test_https_form(self) -> None:
        assert _remote_url_to_slug("https://github.com/dbc-oduffy/agent-klabauter") == "dbc-oduffy/agent-klabauter"

    def test_https_form_with_git_suffix(self) -> None:
        assert _remote_url_to_slug("https://github.com/dbc-oduffy/agent-klabauter.git") == "dbc-oduffy/agent-klabauter"

    def test_empty_string_returns_none(self) -> None:
        assert _remote_url_to_slug("") is None

    def test_unparseable_returns_none(self) -> None:
        assert _remote_url_to_slug("not-a-url") is None

    def test_single_segment_url_returns_none(self) -> None:
        assert _remote_url_to_slug("https://github.com/myrepo") is None

    def test_gitlab_three_segment_url_returns_last_two(self) -> None:
        assert _remote_url_to_slug("https://gitlab.company.com/group/subgroup/repo") == "subgroup/repo"


class TestResolveRepoName:

    def test_resolves_slug_from_ssh_remote(self, tmp_path: Path) -> None:
        fixture_url = "git@github.com:dbc-oduffy/agent-klabauter.git"

        with patch("coordinator_core.ops.emit.context._run_git", return_value=fixture_url):
            result = resolve_repo_name(tmp_path)

        assert result == "dbc-oduffy/agent-klabauter"

    def test_resolves_slug_from_https_remote(self, tmp_path: Path) -> None:
        """Slug is resolved correctly from an HTTPS-form git remote URL.

        Also verifies that ~/.claude's emission reaches META_REPO_NAME_FALLBACK's value via
        the NORMAL resolution path (its own origin remote), not via any catch clause.
        """
        fixture_url = "https://github.com/dbc-oduffy/.example-doctrine-mirror-repo"

        with patch("coordinator_core.ops.emit.context._run_git", return_value=fixture_url):
            result = resolve_repo_name(tmp_path)

        assert result == META_REPO_NAME_FALLBACK

    def test_local_slug_when_no_remote(self, tmp_path: Path) -> None:
        with patch("coordinator_core.ops.emit.context._run_git", return_value=None):
            result = resolve_repo_name(tmp_path)

        assert result == f"local/{tmp_path.name}"

    def test_local_slug_when_remote_url_unparseable(self, tmp_path: Path) -> None:
        with patch("coordinator_core.ops.emit.context._run_git", return_value="not-a-valid-remote-url"):
            result = resolve_repo_name(tmp_path)

        assert result == f"local/{tmp_path.name}"

    def test_does_not_fall_back_to_meta_repo_fallback(self, tmp_path: Path) -> None:
        """On no-remote, resolve_repo_name returns local/<basename>, NEVER META_REPO_NAME_FALLBACK.

        Uses a directory literally named `.example-doctrine-mirror-repo` so the non-equality assertion is
        load-bearing — if the code ever returned META_REPO_NAME_FALLBACK as a runtime catch,
        this test would catch it (unlike a hex-UUID tmp_path whose name can never match).
        Previous form used pytest hex-UUID tmp_path; assertion was trivially true.
        """
        fake_dir = tmp_path / ".example-doctrine-mirror-repo"
        fake_dir.mkdir()

        with patch("coordinator_core.ops.emit.context._run_git", return_value=None):
            result = resolve_repo_name(fake_dir)

        assert result == "local/.example-doctrine-mirror-repo", (
            "local-slug for a .example-doctrine-mirror-repo dir must be local/.example-doctrine-mirror-repo"
        )
        assert result != META_REPO_NAME_FALLBACK, (
            "local-slug must never silently alias to the meta-repo fallback constant; "
            "META_REPO_NAME_FALLBACK is only reached via normal remote resolution"
        )

    def test_error_message_mentions_per_repo_cutover(self, tmp_path: Path) -> None:
        """RuntimeError for UNDERIVABLE repo_root references AC5 for diagnosability.

        Only an underivable repo_root (non-existent path or None) raises; the no-remote
        path (valid dir, no remote) returns local/<basename>.
        """
        non_existent = tmp_path / "does-not-exist"
        with pytest.raises(RuntimeError, match="AC5"):
            resolve_repo_name(non_existent)


class TestEmitContextResolve:

    def test_resolve_succeeds_with_local_slug_when_repo_has_no_remote(self, tmp_path: Path) -> None:
        """EmitContext.resolve() returns ctx.repo_name == local/<basename> when no remote.

        A valid repo_root with no parseable git remote is a local-only / air-gapped repo —
        resolve_repo_name returns local/<basename>; EmitContext.resolve must NOT raise.

        git_branch/git_sha are resolved SPAWN-FREE (C11) — only the remote-URL lookup
        still goes through ``_run_git``, so only that call is patched here.
        """
        def _fake_run_git(repo_root: Path, *args: str):
            if "remote" in args:
                return None
            return None

        with patch("coordinator_core.ops.emit.context._run_git", side_effect=_fake_run_git), patch(
            "coordinator_core.ops.emit.context._resolve_git_branch", return_value="main"
        ), patch(
            "coordinator_core.ops.emit.context._git_state_head_sha", return_value="b" * 40
        ):
            ctx = EmitContext.resolve(tmp_path, tmp_path, tmp_path / "state")

        assert ctx.repo_name == f"local/{tmp_path.name}"
        assert ctx.central_state_root == tmp_path / "state"

    def test_resolve_succeeds_with_valid_remote(self, tmp_path: Path) -> None:
        fixture_url = "git@github.com:dbc-oduffy/agent-klabauter.git"

        def _fake_run_git(repo_root: Path, *args: str):
            if "remote" in args:
                return fixture_url
            return None

        with patch("coordinator_core.ops.emit.context._run_git", side_effect=_fake_run_git), patch(
            "coordinator_core.ops.emit.context._resolve_git_branch", return_value="main"
        ), patch(
            "coordinator_core.ops.emit.context._git_state_head_sha", return_value="c" * 40
        ):
            ctx = EmitContext.resolve(tmp_path, tmp_path, tmp_path / "state")

        assert ctx.repo_name == "dbc-oduffy/agent-klabauter"
        assert ctx.repo_root == tmp_path
        assert ctx.git_branch == "main"
        assert len(ctx.git_sha) == 40
        assert ctx.central_state_root == tmp_path / "state"


class TestResolveGitBranchSpawnFree:

    def test_attached_branch_strips_refs_heads_prefix(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        assert _resolve_git_branch(tmp_path) == "main"

    def test_detached_head_returns_literal_head(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")

        assert _resolve_git_branch(tmp_path) == "HEAD"

    def test_missing_head_file_returns_unknown(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()

        assert _resolve_git_branch(tmp_path) == "unknown"

    def test_no_git_dir_returns_unknown(self, tmp_path: Path) -> None:
        assert _resolve_git_branch(tmp_path) == "unknown"


class TestResolveOnRealRepoIsSpawnFreeForBranchAndSha:

    def test_no_git_subprocess_spawned_for_branch_or_sha(self) -> None:
        import subprocess

        real_repo_root = Path(__file__).resolve().parents[4]
        assert (real_repo_root / ".git").exists(), "expected the agent-klabauter repo root"

        original_run = subprocess.run
        spawned_argvs = []

        def _spy_run(cmd, *args, **kwargs):
            spawned_argvs.append(cmd)
            return original_run(cmd, *args, **kwargs)

        with patch("subprocess.run", side_effect=_spy_run):
            ctx = EmitContext.resolve(real_repo_root, real_repo_root, real_repo_root / "state")

        rev_parse_argvs = [
            argv for argv in spawned_argvs
            if isinstance(argv, list) and "rev-parse" in argv and "remote" not in argv
        ]
        assert rev_parse_argvs == [], (
            f"git_branch/git_sha resolution spawned a subprocess: {rev_parse_argvs!r}"
        )
        assert ctx.git_branch != "unknown"
        assert ctx.git_sha != "unknown"


# ---------------------------------------------------------------------------
# Guard: META_REPO_NAME_FALLBACK is reached via normal resolution, not a catch
# ---------------------------------------------------------------------------

class TestMetaRepoFallbackIsOracleOnly:
    """META_REPO_NAME_FALLBACK holds the expected slug value but is never a runtime default."""

    def test_fallback_constant_holds_example_doctrine_mirror_repo_slug(self) -> None:
        assert META_REPO_NAME_FALLBACK == "dbc-oduffy/.example-doctrine-mirror-repo"

    def test_resolve_repo_name_reaches_fallback_value_via_normal_resolution(
        self, tmp_path: Path
    ) -> None:
        fixture_url = f"git@github.com:{META_REPO_NAME_FALLBACK}.git"

        with patch("coordinator_core.ops.emit.context._run_git", return_value=fixture_url):
            result = resolve_repo_name(tmp_path)

        assert result == META_REPO_NAME_FALLBACK, (
            "Meta-repo slug is reached via normal remote-resolution, not as a catch fallback"
        )
