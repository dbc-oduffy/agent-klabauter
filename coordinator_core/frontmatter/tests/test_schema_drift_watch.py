"""
coordinator_core.frontmatter.tests.test_schema_drift_watch — tests for the
vendored-schema drift watch.

Covers the three verdicts the cadence gate must never confuse:
  no drift        -> MATCH   (clean)
  drift present   -> DRIFT   (surfaced, names the schema)
  DoE unreadable  -> INDETERMINATE, never MATCH and never DRIFT
  DoE absent      -> UNRESOLVED (not applicable — fresh machine / CI without sibling)

Every test builds its own throwaway git repo + schema dir under tmp_path. NOTHING here
touches the real vendored schemas under coordinator_core/frontmatter/schemas/ or the
real DoE clone — a drift test that perturbs the artifact it watches is a test that
leaves the tree dirty.

Negative-spec asserted throughout: scan_vendored_schema_drift NEVER raises. That is
the whole design of check_schema_drift_advisory (non-gating counterpart to the gating
check_schema_drift) and the property this wiring had to preserve.

Spec backlink: coordinator_core/frontmatter/schema_drift_watch.py module docstring.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.frontmatter import schema_drift_watch
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.schema_drift_watch import (
    DEGRADE_REASON_RESOLVER_RAISED,
    DEGRADE_REASON_SOURCE_DIR_ABSENT,
    DEGRADE_REASON_SOURCE_ROOT_UNREGISTERED,
    SCHEMAS_DIR_RUNG_ENGINE_SOURCE,
    SCHEMAS_DIR_RUNG_MODULE_RELATIVE,
    STATUS_DRIFT,
    STATUS_INDETERMINATE,
    STATUS_MATCH,
    STATUS_UNRESOLVED,
    VENDORED_SCHEMAS_DIR,
    _resolve_scan_schemas_dir,
    _resolve_scan_schemas_dir_with_reason,
    check_source_drift_advisory,
    check_source_drift_advisory_batch,
    resolve_doe_repo_path,
    resolve_cockpit_repo_path,
    scan_vendored_schema_drift,
    vendored_schema_paths,
    vendored_source_paths,
)
from coordinator_core.frontmatter.schema_validate import check_schema_drift_advisory_batch
from coordinator_core.git_scope import reset_foreign_repo_probe_memo
from coordinator_core.win_portability import no_console_creationflags

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.usefixtures("widened_foreign_git_timeout"),
]

_SCHEMA_A = "handoff.schema.json"
_SCHEMA_B = "improvement-queue.schema.json"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )


def _schema_body(marker: str) -> str:
    return json.dumps({"$schema": "http://json-schema.org/draft-07/schema#", "title": marker}, indent=2) + "\n"


@pytest.fixture()
def fake_doe(tmp_path: Path) -> Path:
    """A throwaway git repo shaped like a DoE clone: coordinator/schemas/*.schema.json at HEAD."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    repo = tmp_path / "DoE-fake"
    schemas = repo / "coordinator" / "schemas"
    schemas.mkdir(parents=True)
    for name in (_SCHEMA_A, _SCHEMA_B):
        (schemas / name).write_text(_schema_body(name), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "drift watch test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed schemas")
    return repo


@pytest.fixture()
def vendored_dir(tmp_path: Path, fake_doe: Path) -> Path:
    """A throwaway vendored-schema dir, byte-identical to fake_doe's HEAD by default,
    with vendored-from.json recording fake_doe's seed commit as the base."""
    directory = tmp_path / "vendored"
    directory.mkdir()
    manifest = {}
    for name in (_SCHEMA_A, _SCHEMA_B):
        (directory / name).write_text(_schema_body(name), encoding="utf-8")
        blob = subprocess.run(
            ["git", "-C", str(fake_doe), "rev-parse", f"HEAD:coordinator/schemas/{name}"],
            check=True, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            **no_console_creationflags(),
        ).stdout.strip()
        manifest[name] = {"doe_commit": "0" * 40, "blob": blob}
    (directory / "vendored-from.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


class TestVendoredSchemaPaths:
    """The coverage set is globbed from disk, not hand-listed."""

    def test_globs_every_schema_file(self, vendored_dir: Path) -> None:
        names = [p.name for p in vendored_schema_paths(vendored_dir)]
        assert names == sorted([_SCHEMA_A, _SCHEMA_B])

    def test_new_schema_is_covered_without_a_code_change(self, vendored_dir: Path) -> None:
        """A newly vendored schema joins the watch automatically — the whole point."""
        (vendored_dir / "brand-new.schema.json").write_text(_schema_body("new"), encoding="utf-8")
        names = [p.name for p in vendored_schema_paths(vendored_dir)]
        assert "brand-new.schema.json" in names

    def test_missing_directory_returns_empty_not_raise(self, tmp_path: Path) -> None:
        assert vendored_schema_paths(tmp_path / "nope") == []

    def test_ignores_non_schema_files(self, vendored_dir: Path) -> None:
        (vendored_dir / "README.md").write_text("not a schema\n", encoding="utf-8")
        names = [p.name for p in vendored_schema_paths(vendored_dir)]
        assert "README.md" not in names

    def test_excludes_generated_not_vendored_memo_schemas(self, vendored_dir: Path) -> None:
        """cross-repo-memo.schema.json / archived-memo.schema.json are agent-klabauter-
        GENERATED projections (Decision-0, C5), never DoE-vendored copies — if one
        ever lands in this dir by mistake it must not silently join the watch."""
        (vendored_dir / "cross-repo-memo.schema.json").write_text(_schema_body("x"), encoding="utf-8")
        (vendored_dir / "archived-memo.schema.json").write_text(_schema_body("y"), encoding="utf-8")
        names = [p.name for p in vendored_schema_paths(vendored_dir)]
        assert "cross-repo-memo.schema.json" not in names
        assert "archived-memo.schema.json" not in names


class TestNoDrift:
    """Vendored copies byte-identical to DoE HEAD -> MATCH, clean."""

    def test_all_match_yields_match(self, fake_doe: Path, vendored_dir: Path) -> None:
        report = scan_vendored_schema_drift(fake_doe, vendored_dir)
        assert report["status"] == STATUS_MATCH
        assert report["drifted"] == []
        assert report["indeterminate"] == []
        assert report["checked"] == 2
        assert sorted(report["matched"]) == sorted([_SCHEMA_A, _SCHEMA_B])


class TestDriftSurfaced:
    """A diverged vendored copy is surfaced and named."""

    def test_single_drift_is_surfaced(self, fake_doe: Path, vendored_dir: Path) -> None:
        (vendored_dir / _SCHEMA_B).write_text(_schema_body("LOCALLY CHANGED"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert [d["schema"] for d in report["drifted"]] == [_SCHEMA_B]
        assert report["matched"] == [_SCHEMA_A]
        assert _SCHEMA_B in report["summary"]
        assert "re-vendor" in report["summary"].lower()

    def test_doe_moving_forward_is_surfaced(self, fake_doe: Path, vendored_dir: Path) -> None:
        """The real-world shape: DoE commits a change, our pin stays put."""
        (fake_doe / "coordinator" / "schemas" / _SCHEMA_B).write_text(
            _schema_body("DoE MOVED"), encoding="utf-8"
        )
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE evolves the schema")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert [d["schema"] for d in report["drifted"]] == [_SCHEMA_B]

    def test_drift_outranks_indeterminate(self, fake_doe: Path, vendored_dir: Path) -> None:
        """One observed divergence must not be masked by another schema being unreadable."""
        (vendored_dir / _SCHEMA_B).write_text(_schema_body("LOCALLY CHANGED"), encoding="utf-8")
        # A vendored file with no counterpart at DoE HEAD -> indeterminate.
        (vendored_dir / "orphan.schema.json").write_text(_schema_body("orphan"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert [d["schema"] for d in report["drifted"]] == [_SCHEMA_B]
        assert [d["schema"] for d in report["indeterminate"]] == ["orphan.schema.json"]


class TestDriftDirection:
    """The `direction` key on each drifted entry, and its rendering in `summary`."""

    def test_local_addition_is_we_are_ahead(self, fake_doe: Path, vendored_dir: Path) -> None:
        vendored = json.loads((vendored_dir / _SCHEMA_B).read_text(encoding="utf-8"))
        vendored["extra_local_field"] = "only on our side"
        (vendored_dir / _SCHEMA_B).write_text(json.dumps(vendored, indent=2) + "\n", encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert report["drifted"][0]["direction"] == "we-are-ahead"
        assert f"{_SCHEMA_B} [we-are-ahead]" in report["summary"]

    def test_we_are_ahead_is_not_told_to_re_vendor(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        """The regression this branch exists to stop: re-vendoring a locally-ahead
        file discards the local work. The remediation must name the real move."""
        vendored = json.loads((vendored_dir / _SCHEMA_B).read_text(encoding="utf-8"))
        vendored["extra_local_field"] = "only on our side"
        (vendored_dir / _SCHEMA_B).write_text(json.dumps(vendored, indent=2) + "\n", encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["drifted"][0]["direction"] == "we-are-ahead"
        assert "Upstream has moved since the pin" not in report["summary"]
        assert (
            "Local is ahead of the pin — upstream the local change or ratify the fork; "
            "re-vendoring discards it."
        ) in report["summary"]

    def test_a_we_are_ahead_file_in_a_mixed_set_keeps_both_remediation_lines(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_A
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["extra_upstream_field"] = "only on DoE's side"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE adds a field")

        vendored = json.loads((vendored_dir / _SCHEMA_B).read_text(encoding="utf-8"))
        vendored["extra_local_field"] = "only on our side"
        (vendored_dir / _SCHEMA_B).write_text(json.dumps(vendored, indent=2) + "\n", encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        directions = {d["schema"]: d["direction"] for d in report["drifted"]}
        assert directions == {_SCHEMA_A: "we-are-behind", _SCHEMA_B: "we-are-ahead"}
        # Both remediations, because the batch carries drift in both directions.
        # A single global line keyed off `any(we-ahead)` used to swallow the
        # re-vendor instruction here, leaving the genuinely-stale _SCHEMA_A
        # told to upstream a change it does not have.
        assert "Upstream has moved since the pin — re-vendor." in report["summary"]
        assert (
            "Local is ahead of the pin — upstream the local change or ratify the "
            "fork; re-vendoring discards it."
        ) in report["summary"]

    def test_we_are_behind_keeps_the_re_vendor_remediation(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["extra_upstream_field"] = "only on DoE's side"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE adds a field")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["drifted"][0]["direction"] == "we-are-behind"
        assert report["summary"].endswith("Upstream has moved since the pin — re-vendor.")

    def test_doe_addition_is_we_are_behind(self, fake_doe: Path, vendored_dir: Path) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["extra_upstream_field"] = "only on DoE's side"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE adds a field")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert report["drifted"][0]["direction"] == "we-are-behind"
        assert f"{_SCHEMA_B} [we-are-behind]" in report["summary"]

    def test_independent_changes_on_both_sides_is_both(self, fake_doe: Path, vendored_dir: Path) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["title"] = "DoE renamed it"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE renames")

        vendored = json.loads((vendored_dir / _SCHEMA_B).read_text(encoding="utf-8"))
        vendored["title"] = "we renamed it differently"
        (vendored_dir / _SCHEMA_B).write_text(json.dumps(vendored, indent=2) + "\n", encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert report["drifted"][0]["direction"] == "both"
        assert f"{_SCHEMA_B} [both]" in report["summary"]

    def test_missing_direction_renders_direction_unknown(
        self, fake_doe: Path, vendored_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An older advisory build that omits `direction` degrades to a legible
        placeholder rather than a bare KeyError or a blank segment."""
        real_advisory = __import__(
            "coordinator_core.frontmatter.schema_validate",
            fromlist=["check_schema_drift_advisory_batch"],
        ).check_schema_drift_advisory_batch

        def _advisory_without_direction(schema_paths, doe_repo_path):
            results = real_advisory(schema_paths, doe_repo_path)
            for result in results:
                result.pop("direction", None)
            return results

        monkeypatch.setattr(
            "coordinator_core.frontmatter.schema_drift_watch.check_schema_drift_advisory_batch",
            _advisory_without_direction,
        )
        (vendored_dir / _SCHEMA_B).write_text(_schema_body("LOCALLY CHANGED"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert report["drifted"][0]["direction"] is None
        assert f"{_SCHEMA_B} [direction unknown]" in report["summary"]


class TestDriftSchemaVersions:
    """local_version/doe_version threaded onto each drifted[] entry — passed through
    verbatim from check_schema_drift_advisory, never re-parsed by this module (see
    the module docstring's "SHAPE TO AVOID" note).

    Spec backlink: cross-repo/inbox/2026-07-26-coordinator-content-repo-em-schema-drift-watch-seam-and-tolerance-ratification.md
    """

    def test_drifted_entry_carries_both_versions(self, fake_doe: Path, vendored_dir: Path) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["x-schema-version"] = "2.0.0"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE bumps x-schema-version")

        vendored = json.loads((vendored_dir / _SCHEMA_B).read_text(encoding="utf-8"))
        vendored["x-schema-version"] = "1.0.0"
        (vendored_dir / _SCHEMA_B).write_text(json.dumps(vendored, indent=2) + "\n", encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        entry = report["drifted"][0]
        assert entry["local_version"] == "1.0.0"
        assert entry["doe_version"] == "2.0.0"

    def test_missing_version_keys_render_none(self, fake_doe: Path, vendored_dir: Path) -> None:
        """Neither fixture schema declares x-schema-version by default -> both None,
        not an exception or a fabricated value."""
        (vendored_dir / _SCHEMA_A).write_text(_schema_body("LOCALLY CHANGED"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        entry = report["drifted"][0]
        assert entry["local_version"] is None
        assert entry["doe_version"] is None


class TestDriftBumpClass:
    """local_bump_class/doe_bump_class/doe_bump_note threaded onto each drifted[]
    entry — passed through verbatim from check_schema_drift_advisory, never
    re-parsed by this module (see the module docstring's "SHAPE TO AVOID" note),
    and surfaced next to the direction marker in the DRIFT summary line. This
    module never derives a hold/no-hold verdict from the class (DR-097 §
    Reconciliation — holding is axis-dependent and out of scope here).

    Spec backlink: cross-repo/inbox/2026-07-27-coordinator-content-repo-em-bump-class-shipped-and-a-correction.md
    """

    def test_drifted_entry_carries_bump_class_and_note(self, fake_doe: Path, vendored_dir: Path) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["x-bump-class"] = "nested-field-additive"
        doe_schema["x-bump-note"] = "added an optional field"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE declares a bump class")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        entry = report["drifted"][0]
        assert entry["local_bump_class"] is None
        assert entry["doe_bump_class"] == "nested-field-additive"
        assert entry["doe_bump_note"] == "added an optional field"

    def test_summary_line_carries_bump_class_next_to_direction(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        doe_schema_path = fake_doe / "coordinator" / "schemas" / _SCHEMA_B
        doe_schema = json.loads(doe_schema_path.read_text(encoding="utf-8"))
        doe_schema["x-bump-class"] = "major"
        doe_schema_path.write_text(json.dumps(doe_schema, indent=2) + "\n", encoding="utf-8")
        _git(fake_doe, "add", "-A")
        _git(fake_doe, "commit", "-q", "-m", "DoE declares a major bump")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        assert f"{_SCHEMA_B} [we-are-behind, bump-class major]" in report["summary"]

    def test_missing_bump_class_keys_render_none_and_no_summary_segment(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        """Neither fixture schema declares x-bump-class by default -> None on both
        sides, and the summary line's bracket carries no bump-class segment."""
        (vendored_dir / _SCHEMA_B).write_text(_schema_body("LOCALLY CHANGED"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_DRIFT
        entry = report["drifted"][0]
        assert entry["local_bump_class"] is None
        assert entry["doe_bump_class"] is None
        assert entry["doe_bump_note"] is None
        assert f"{_SCHEMA_B} [{entry['direction']}]" in report["summary"]
        assert "bump-class" not in report["summary"]


class TestIndeterminate:
    """Unreadable DoE side -> INDETERMINATE. Never MATCH (silent green), never DRIFT (false alarm)."""

    def test_not_a_git_repo_is_indeterminate(self, tmp_path: Path, vendored_dir: Path) -> None:
        not_a_repo = tmp_path / "not-a-repo"
        (not_a_repo / "coordinator" / "schemas").mkdir(parents=True)

        report = scan_vendored_schema_drift(not_a_repo, vendored_dir)

        assert report["status"] == STATUS_INDETERMINATE
        assert report["drifted"] == []
        assert len(report["indeterminate"]) == 2
        assert "INDETERMINATE" in report["summary"]
        assert "did not run" in report["summary"]

    def test_schema_absent_at_doe_head_is_indeterminate(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        (vendored_dir / "orphan.schema.json").write_text(_schema_body("orphan"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, vendored_dir)

        assert report["status"] == STATUS_INDETERMINATE
        assert [d["schema"] for d in report["indeterminate"]] == ["orphan.schema.json"]
        assert report["drifted"] == []

    def test_empty_vendored_set_is_indeterminate_not_vacuous_match(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        empty = tmp_path / "empty-vendored"
        empty.mkdir()

        report = scan_vendored_schema_drift(fake_doe, empty)

        assert report["status"] == STATUS_INDETERMINATE
        assert report["checked"] == 0


class TestDoeCloneAbsent:
    """No DoE clone at all -> UNRESOLVED. Graceful, not an explosion, not a fault."""

    def test_unresolvable_content_root_yields_unresolved(
        self, tmp_path: Path, vendored_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "coordinator_core.frontmatter.schema_drift_watch.resolve_doe_repo_path",
            lambda: None,
        )
        report = scan_vendored_schema_drift(None, vendored_dir)

        assert report["status"] == STATUS_UNRESOLVED
        assert report["doe_repo_path"] is None
        assert report["checked"] == 0
        assert report["drifted"] == []

    def test_nonexistent_path_resolves_to_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ladder rungs that do not carry coordinator/schemas/ are rejected, not returned."""
        monkeypatch.setenv("REPO_CONTENT_ROOT", str(tmp_path / "does-not-exist"))
        monkeypatch.setattr(
            "coordinator_core.frontmatter.schema_drift_watch.read_content_root",
            lambda: str(tmp_path / "also-not-there"),
        )
        # The sibling-layout rung may legitimately resolve on a dev machine; only assert
        # that a bogus env/pointer never wins.
        resolved = resolve_doe_repo_path()
        assert resolved != tmp_path / "does-not-exist"
        assert resolved != tmp_path / "also-not-there"

    def test_env_override_wins_when_valid(
        self, fake_doe: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REPO_CONTENT_ROOT", str(fake_doe))
        assert resolve_doe_repo_path() == fake_doe


class TestNeverRaises:
    """The non-gating contract: no input shape may produce an exception."""

    @pytest.mark.parametrize(
        "doe, vendored",
        [
            ("/definitely/not/here", "/also/not/here"),
            ("", ""),
            ("/dev/null", "/dev/null"),
        ],
    )
    def test_hostile_inputs_return_a_verdict(self, doe: str, vendored: str) -> None:
        report = scan_vendored_schema_drift(doe or None, vendored or None)
        assert report["status"] in {
            STATUS_MATCH,
            STATUS_DRIFT,
            STATUS_INDETERMINATE,
            STATUS_UNRESOLVED,
        }
        assert isinstance(report["summary"], str) and report["summary"]

    def test_indeterminate_is_never_reported_as_drift(
        self, tmp_path: Path, vendored_dir: Path
    ) -> None:
        """Regression guard on the exact confusion the advisory was designed to avoid."""
        broken_doe = tmp_path / "broken"
        (broken_doe / "coordinator" / "schemas").mkdir(parents=True)

        report = scan_vendored_schema_drift(broken_doe, vendored_dir)

        assert report["drifted"] == []
        assert report["status"] != STATUS_DRIFT
        assert report["status"] != STATUS_MATCH


class TestAdvisoryDeterminateKey:
    """The discriminator the watch relies on to tell 'matches' from 'could not read'."""

    def test_match_is_determinate(self, fake_doe: Path, vendored_dir: Path) -> None:
        from coordinator_core.frontmatter.schema_validate import check_schema_drift_advisory

        result = check_schema_drift_advisory(vendored_dir / _SCHEMA_A, fake_doe)
        assert result["diverged"] is False
        assert result["determinate"] is True

    def test_unreadable_is_not_determinate(self, tmp_path: Path, vendored_dir: Path) -> None:
        from coordinator_core.frontmatter.schema_validate import check_schema_drift_advisory

        result = check_schema_drift_advisory(vendored_dir / _SCHEMA_A, tmp_path / "not-a-repo")
        assert result["diverged"] is False, "unreadable must never be reported as drift"
        assert result["determinate"] is False

    def test_drift_is_determinate(self, fake_doe: Path, vendored_dir: Path) -> None:
        from coordinator_core.frontmatter.schema_validate import check_schema_drift_advisory

        (vendored_dir / _SCHEMA_A).write_text(_schema_body("CHANGED"), encoding="utf-8")
        result = check_schema_drift_advisory(vendored_dir / _SCHEMA_A, fake_doe)
        assert result["diverged"] is True
        assert result["determinate"] is True


class TestSchemaAdvisoryBatch:
    """`check_schema_drift_advisory_batch` — the DoE-side twin of the cockpit batch below.

    Same two properties: the process count does not grow with N, and per-entry
    verdicts survive the batching."""

    def test_results_align_with_inputs_and_mix_verdicts(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        (vendored_dir / _SCHEMA_A).write_text(_schema_body("CHANGED"), encoding="utf-8")
        absent = vendored_dir / "not-vendored-in-doe.schema.json"
        absent.write_text(_schema_body("absent"), encoding="utf-8")
        paths = [vendored_dir / _SCHEMA_A, vendored_dir / _SCHEMA_B, absent]

        results = check_schema_drift_advisory_batch(paths, fake_doe)

        assert [r["schema"] for r in results] == [p.name for p in paths]
        assert (results[0]["diverged"], results[0]["determinate"]) == (True, True)
        assert (results[1]["diverged"], results[1]["determinate"]) == (False, True)
        assert (results[2]["diverged"], results[2]["determinate"]) == (False, False), (
            "a schema absent from DoE HEAD is indeterminate for THAT entry only"
        )

    def test_process_count_does_not_grow_with_the_set(
        self, fake_doe: Path, vendored_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawns: list[list[str]] = []
        real_run = subprocess.run

        def counting_run(argv, *args, **kwargs):  # type: ignore[no-untyped-def]
            spawns.append(list(argv))
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", counting_run)

        reset_foreign_repo_probe_memo()
        check_schema_drift_advisory_batch([vendored_dir / _SCHEMA_A], fake_doe)
        after_one = len(spawns)
        reset_foreign_repo_probe_memo()
        two = check_schema_drift_advisory_batch(
            [vendored_dir / _SCHEMA_A, vendored_dir / _SCHEMA_B], fake_doe
        )

        assert len(two) == 2
        assert len(spawns) - after_one == after_one, (
            f"two schemas cost {len(spawns) - after_one} spawns against {after_one} for one: "
            f"{spawns[after_one:]}"
        )

    def test_empty_set_spawns_nothing(self, fake_doe: Path) -> None:
        assert check_schema_drift_advisory_batch([], fake_doe) == []

    def test_unreadable_doe_repo_is_indeterminate_for_every_entry(
        self, tmp_path: Path, vendored_dir: Path
    ) -> None:
        results = check_schema_drift_advisory_batch(
            [vendored_dir / _SCHEMA_A, vendored_dir / _SCHEMA_B], tmp_path / "not-a-repo"
        )
        assert all(r["determinate"] is False for r in results)
        assert all(r["diverged"] is False for r in results), (
            "unreadable must never be reported as drift"
        )


# ---------------------------------------------------------------------------
# Parallel `*.vendor.ts`-vs-cockpit-HEAD comparison (C7, 2026-08-19) — the
# durability gap C1's parity check does not close on its own: this watch is
# what surfaces cockpit editing `mintContributorId` out from under agent-klabauter's
# transcribed derivation. Same verdict vocabulary, same non-gating negative-
# spec, glob-derived coverage set, deliberately mirrored test shape.
# ---------------------------------------------------------------------------

_VENDOR_SOURCE_NAME = "contributor-id.vendor.ts"
_COCKPIT_SOURCE_REL_PATH = "src/lib/identity/contributor-id.ts"


def _vendor_source_body(marker: str) -> str:
    return (
        f"// cockpit-source-path: {_COCKPIT_SOURCE_REL_PATH}\n"
        f"// cockpit-source-pin: deadbeef (test fixture)\n"
        f"export function mintContributorId(x) {{ return {marker!r}; }}\n"
    )


def _cockpit_upstream_body(marker: str) -> str:
    return f"export function mintContributorId(x) {{ return {marker!r}; }}\n"


@pytest.fixture()
def fake_cockpit(tmp_path: Path) -> Path:
    """A throwaway git repo shaped like an cockpit clone: src/lib/identity/*.ts at HEAD."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    repo = tmp_path / "cockpit-fake"
    source_dir = repo / "src" / "lib" / "identity"
    source_dir.mkdir(parents=True)
    (source_dir / "contributor-id.ts").write_text(_cockpit_upstream_body("SAME"), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "drift watch test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed cockpit source")
    return repo


@pytest.fixture()
def vendored_source_dir(tmp_path: Path) -> Path:
    """A throwaway vendored-source dir, matching fake_cockpit's HEAD body by default."""
    directory = tmp_path / "vendored-source"
    directory.mkdir()
    (directory / _VENDOR_SOURCE_NAME).write_text(_vendor_source_body("SAME"), encoding="utf-8")
    return directory


class TestVendoredSourcePaths:
    """The cockpit-source coverage set is globbed from disk, same posture as the schema one."""

    def test_globs_every_vendor_ts_file(self, vendored_source_dir: Path) -> None:
        names = [p.name for p in vendored_source_paths(vendored_source_dir)]
        assert names == [_VENDOR_SOURCE_NAME]

    def test_new_vendor_ts_is_covered_without_a_code_change(self, vendored_source_dir: Path) -> None:
        (vendored_source_dir / "brand-new.vendor.ts").write_text(
            _vendor_source_body("new"), encoding="utf-8"
        )
        names = [p.name for p in vendored_source_paths(vendored_source_dir)]
        assert "brand-new.vendor.ts" in names

    def test_missing_directory_returns_empty_not_raise(self, tmp_path: Path) -> None:
        assert vendored_source_paths(tmp_path / "nope") == []

    def test_ignores_non_vendor_ts_files(self, vendored_source_dir: Path) -> None:
        (vendored_source_dir / "README.md").write_text("not a vendor file\n", encoding="utf-8")
        names = [p.name for p in vendored_source_paths(vendored_source_dir)]
        assert "README.md" not in names


class TestSourceDriftAdvisory:
    """check_source_drift_advisory: the header-strip comparison, and its negative-spec."""

    def test_match_when_body_equals_cockpit_head(
        self, fake_cockpit: Path, vendored_source_dir: Path
    ) -> None:
        result = check_source_drift_advisory(
            vendored_source_dir / _VENDOR_SOURCE_NAME, fake_cockpit
        )
        assert result["diverged"] is False
        assert result["determinate"] is True

    def test_drift_when_cockpit_moves(self, fake_cockpit: Path, vendored_source_dir: Path) -> None:
        (fake_cockpit / "src" / "lib" / "identity" / "contributor-id.ts").write_text(
            _cockpit_upstream_body("CHANGED"), encoding="utf-8"
        )
        _git(fake_cockpit, "add", "-A")
        _git(fake_cockpit, "commit", "-q", "-m", "cockpit evolves mintContributorId")

        result = check_source_drift_advisory(
            vendored_source_dir / _VENDOR_SOURCE_NAME, fake_cockpit
        )
        assert result["diverged"] is True
        assert result["determinate"] is True

    def test_unreadable_cockpit_repo_is_indeterminate_never_match(
        self, tmp_path: Path, vendored_source_dir: Path
    ) -> None:
        result = check_source_drift_advisory(
            vendored_source_dir / _VENDOR_SOURCE_NAME, tmp_path / "not-a-repo"
        )
        assert result["diverged"] is False, "unreadable must never be reported as drift"
        assert result["determinate"] is False

    def test_missing_header_is_indeterminate(self, fake_cockpit: Path, tmp_path: Path) -> None:
        headerless_dir = tmp_path / "headerless"
        headerless_dir.mkdir()
        headerless = headerless_dir / _VENDOR_SOURCE_NAME
        headerless.write_text(_cockpit_upstream_body("SAME"), encoding="utf-8")

        result = check_source_drift_advisory(headerless, fake_cockpit)

        assert result["diverged"] is False
        assert result["determinate"] is False

    def test_header_annotation_is_not_itself_drift(
        self, fake_cockpit: Path, vendored_source_dir: Path
    ) -> None:
        """The agent-klabauter-local header lines must not register as a divergence from
        cockpit's own file, which never carries them."""
        result = check_source_drift_advisory(
            vendored_source_dir / _VENDOR_SOURCE_NAME, fake_cockpit
        )
        assert result["diverged"] is False


class TestSourceDriftAdvisoryBatch:
    """check_source_drift_advisory_batch: the batched primary the per-file seam delegates to.

    The per-file form spawned twice PER FILE — a loop-invariant `foreign_repo_unusable_reason`
    probe plus a `git show HEAD:<path>` — so a vendored set of N cost 2N processes on a daily
    cadence surface. These pin the two properties that buy: the process count does not grow with
    N, and per-entry verdicts survive the batching (one unresolvable file must not blind the
    rest, and results must stay aligned to their inputs)."""

    @staticmethod
    def _multi(vendored_source_dir: Path, fake_cockpit: Path) -> list[Path]:
        """Three vendored files against one cockpit HEAD: match, drift, headerless."""
        drifted = vendored_source_dir / "drifted.vendor.ts"
        drifted.write_text(
            f"// cockpit-source-path: {_COCKPIT_SOURCE_REL_PATH}\n"
            f"// cockpit-source-pin: deadbeef (test fixture)\n"
            f"export function mintContributorId(x) {{ return 'MOVED'; }}\n",
            encoding="utf-8",
        )
        headerless = vendored_source_dir / "headerless.vendor.ts"
        headerless.write_text(_cockpit_upstream_body("SAME"), encoding="utf-8")
        return [vendored_source_dir / _VENDOR_SOURCE_NAME, drifted, headerless]

    def test_results_align_with_inputs_and_mix_verdicts(
        self, fake_cockpit: Path, vendored_source_dir: Path
    ) -> None:
        paths = self._multi(vendored_source_dir, fake_cockpit)
        results = check_source_drift_advisory_batch(paths, fake_cockpit)

        assert [r["schema"] for r in results] == [p.name for p in paths]
        assert (results[0]["diverged"], results[0]["determinate"]) == (False, True)
        assert (results[1]["diverged"], results[1]["determinate"]) == (True, True)
        assert (results[2]["diverged"], results[2]["determinate"]) == (False, False), (
            "an unresolvable header must be indeterminate for THAT entry only"
        )

    def test_process_count_does_not_grow_with_the_set(
        self, fake_cockpit: Path, vendored_source_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The amplification property itself, guarded here as well as by the repo-wide
        collector: comparing three files must cost the same spawns as comparing one.

        The probe memo is dropped before each measurement so this pins the BATCH
        property alone. Left in place the second call would be cheaper still (the
        repo probe is memoised per process) — a real saving, measured by
        `test_repeat_batch_reuses_the_memoised_repo_probe`, but not the property
        under test here."""
        spawns: list[list[str]] = []
        real_run = subprocess.run

        def counting_run(argv, *args, **kwargs):  # type: ignore[no-untyped-def]
            spawns.append(list(argv))
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", counting_run)

        reset_foreign_repo_probe_memo()
        one = check_source_drift_advisory_batch(
            [vendored_source_dir / _VENDOR_SOURCE_NAME], fake_cockpit
        )
        after_one = len(spawns)
        reset_foreign_repo_probe_memo()
        three = check_source_drift_advisory_batch(
            self._multi(vendored_source_dir, fake_cockpit), fake_cockpit
        )

        assert len(one) == 1 and len(three) == 3
        assert len(spawns) - after_one == after_one, (
            f"three files cost {len(spawns) - after_one} spawns against {after_one} for one: "
            f"{spawns[after_one:]}"
        )

    def test_empty_set_spawns_nothing(self, fake_cockpit: Path) -> None:
        assert check_source_drift_advisory_batch([], fake_cockpit) == []

    def test_repeat_batch_reuses_the_memoised_repo_probe(
        self, fake_cockpit: Path, vendored_source_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The second batch against the same clone costs ONE spawn, not two.

        `git_scope.foreign_repo_unusable_reason` is memoised per (realpath, pid), so
        the loop-invariant repo probe is paid once per process however many surfaces
        ask. Without it the same clone is re-probed from scratch by every caller.
        """
        spawns: list[list[str]] = []
        real_run = subprocess.run

        def counting_run(argv, *args, **kwargs):  # type: ignore[no-untyped-def]
            spawns.append(list(argv))
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", counting_run)

        paths = [vendored_source_dir / _VENDOR_SOURCE_NAME]
        reset_foreign_repo_probe_memo()
        check_source_drift_advisory_batch(paths, fake_cockpit)
        cold = len(spawns)
        check_source_drift_advisory_batch(paths, fake_cockpit)

        assert cold == 2, f"cold batch should be probe + cat-file: {spawns[:cold]}"
        assert len(spawns) - cold == 1, (
            f"warm batch re-probed the clone instead of reusing the memo: {spawns[cold:]}"
        )

    def test_unreadable_cockpit_repo_is_indeterminate_for_every_entry(
        self, tmp_path: Path, vendored_source_dir: Path, fake_cockpit: Path
    ) -> None:
        results = check_source_drift_advisory_batch(
            self._multi(vendored_source_dir, fake_cockpit), tmp_path / "not-a-repo"
        )
        assert all(r["determinate"] is False for r in results)
        assert all(r["diverged"] is False for r in results), (
            "unreadable must never be reported as drift"
        )


class TestCockpitRepoPathResolution:
    """resolve_cockpit_repo_path ladder: REPO_EXAMPLE_COCKPIT_REPO, then registry."""

    def test_no_rungs_resolve_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("REPO_EXAMPLE_COCKPIT_REPO", raising=False)
        monkeypatch.setattr(
            "coordinator_core.frontmatter.schema_drift_watch.registry_get",
            lambda key: None,
        )
        assert resolve_cockpit_repo_path() is None

    def test_env_override_wins_when_valid(
        self, fake_cockpit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "author")
        monkeypatch.setenv("REPO_EXAMPLE_COCKPIT_REPO", str(fake_cockpit))
        assert resolve_cockpit_repo_path() == fake_cockpit

    def test_non_author_profile_resolves_no_cockpit_clone(
        self, fake_cockpit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("coordinator_core.machine_profile.machine_profile", lambda: "consumer")
        monkeypatch.setenv("REPO_EXAMPLE_COCKPIT_REPO", str(fake_cockpit))
        assert resolve_cockpit_repo_path() is None

    def test_bogus_env_override_does_not_win(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REPO_EXAMPLE_COCKPIT_REPO", str(tmp_path / "does-not-exist"))
        monkeypatch.setattr(
            "coordinator_core.frontmatter.schema_drift_watch.registry_get",
            lambda key: None,
        )
        assert resolve_cockpit_repo_path() is None


class TestAggregateIncludesCockpitSource:
    """scan_vendored_schema_drift's aggregate verdict includes the cockpit-source row."""

    def test_source_match_folds_into_overall_match(
        self, fake_doe: Path, fake_cockpit: Path, tmp_path: Path
    ) -> None:
        directory = tmp_path / "combined"
        directory.mkdir()
        for name in (_SCHEMA_A, _SCHEMA_B):
            (directory / name).write_text(_schema_body(name), encoding="utf-8")
        (directory / _VENDOR_SOURCE_NAME).write_text(_vendor_source_body("SAME"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, directory, fake_cockpit)

        assert report["status"] == STATUS_MATCH
        assert report["checked"] == 3
        assert _VENDOR_SOURCE_NAME in report["matched"]
        assert report["cockpit_repo_path"] == str(fake_cockpit)

    def test_cockpit_drift_surfaces_even_when_doe_side_matches(
        self, fake_doe: Path, fake_cockpit: Path, tmp_path: Path
    ) -> None:
        directory = tmp_path / "combined"
        directory.mkdir()
        for name in (_SCHEMA_A, _SCHEMA_B):
            (directory / name).write_text(_schema_body(name), encoding="utf-8")
        (directory / _VENDOR_SOURCE_NAME).write_text(_vendor_source_body("SAME"), encoding="utf-8")

        (fake_cockpit / "src" / "lib" / "identity" / "contributor-id.ts").write_text(
            _cockpit_upstream_body("CHANGED"), encoding="utf-8"
        )
        _git(fake_cockpit, "add", "-A")
        _git(fake_cockpit, "commit", "-q", "-m", "cockpit moves mintContributorId")

        report = scan_vendored_schema_drift(fake_doe, directory, fake_cockpit)

        assert report["status"] == STATUS_DRIFT
        assert [d["schema"] for d in report["drifted"]] == [_VENDOR_SOURCE_NAME]
        assert sorted(report["matched"]) == sorted([_SCHEMA_A, _SCHEMA_B])

    def test_cockpit_unresolved_is_indeterminate_not_masked(
        self, fake_doe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = tmp_path / "combined"
        directory.mkdir()
        for name in (_SCHEMA_A, _SCHEMA_B):
            (directory / name).write_text(_schema_body(name), encoding="utf-8")
        (directory / _VENDOR_SOURCE_NAME).write_text(_vendor_source_body("SAME"), encoding="utf-8")

        report = scan_vendored_schema_drift(fake_doe, directory, tmp_path / "no-cockpit-here")

        assert report["status"] == STATUS_INDETERMINATE
        assert [d["schema"] for d in report["indeterminate"]] == [_VENDOR_SOURCE_NAME]
        # Restore assertion dropped as accidental collateral
        # of appending TestResolveScanSchemasDir below; the docstring's coverage claim
        # (an unresolved cockpit side must not mask real JSON-schema matches) needs it.
        assert sorted(report["matched"]) == sorted([_SCHEMA_A, _SCHEMA_B])


class TestResolveScanSchemasDir:
    """The scan-only directory resolver (C1) — see `schema_drift_watch._resolve_scan_schemas_dir`.

    Fixture directories all live under `tmp_path`; nothing here depends on a real
    agent-klabauter or agent-klabauter checkout existing on this host.
    """

    def test_explicit_schemas_dir_wins_outright(self, tmp_path: Path) -> None:
        # Rung 1 returns before any mirror
        # lookup is consulted, so an explicit arg needs no mirror/source
        # fixture or monkeypatches to prove it wins; trimmed to the assertion.
        explicit = tmp_path / "explicit-schemas"
        explicit.mkdir()

        assert _resolve_scan_schemas_dir(explicit) == explicit

    def test_mirror_with_existing_source_dir_resolves_to_source_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"
        source_root = tmp_path / "source"
        source_schemas = source_root / "coordinator_core" / "frontmatter" / "schemas"
        source_schemas.mkdir(parents=True)

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: str(source_root))

        result = _resolve_scan_schemas_dir(None)

        assert result == source_schemas

    def test_source_root_none_falls_back_to_module_relative(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: None)

        assert _resolve_scan_schemas_dir(None) == VENDORED_SCHEMAS_DIR

    def test_resolved_source_dir_absent_falls_back_to_module_relative(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"
        source_root = tmp_path / "source-without-schemas"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: str(source_root))

        assert _resolve_scan_schemas_dir(None) == VENDORED_SCHEMAS_DIR

    def test_not_a_mirror_falls_back_to_module_relative(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live_root = tmp_path / "live-working-tree"
        source_root = tmp_path / "source"
        source_schemas = source_root / "coordinator_core" / "frontmatter" / "schemas"
        source_schemas.mkdir(parents=True)

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(live_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: False)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: str(source_root))

        assert _resolve_scan_schemas_dir(None) == VENDORED_SCHEMAS_DIR

    def test_engine_root_raising_falls_back_to_module_relative(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise() -> str:
            raise RuntimeError("no engine root registered")

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", _raise)

        assert _resolve_scan_schemas_dir(None) == VENDORED_SCHEMAS_DIR

    # Removed
    # test_is_published_engine_mirror_raising_falls_back_to_module_relative:
    # same single `except Exception` and same assertion as
    # test_engine_root_raising_falls_back_to_module_relative above; which call
    # inside the try raises is a monkeypatch property, not a code branch.
    #
    # Also removed test_vendored_schemas_dir_is_still_module_relative: it
    # re-executed VENDORED_SCHEMAS_DIR's own defining expression and compared
    # the result to the constant, so it could not fail for the hazard its
    # docstring named. That hazard (in-repo consumers getting silently
    # repointed) does not apply to this constant regardless — baton_class.py
    # and both write-guards each define their own module-relative copy rather
    # than importing VENDORED_SCHEMAS_DIR (baton_class.py documents the
    # non-import as deliberate); nothing outside this module imports it. No
    # replacement pin written on that premise.


class TestResolveScanSchemasDirWithReason:
    """Y4 fix — state/bug-backlog/2026-09-09-the-drift-scan-has-the-right-
    rung-and-falls-through-it-silently.yaml.

    `_resolve_scan_schemas_dir`'s bare `except Exception: pass` used to make
    every rung-2 failure — a raising resolver, an unregistered source root,
    an absent resolved directory — indistinguishable from "rung 2 does not
    apply here". `_resolve_scan_schemas_dir_with_reason` is the same
    resolution with the cause attached; these tests are the "is a rung-2
    failure observable" proof this row asks for, and they FAIL against the
    pre-fix code (which has no such function to import at all — an
    ImportError, not an assertion failure, on the pre-fix tree).
    """

    def test_resolver_raising_is_distinguished_as_a_defect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise() -> str:
            raise RuntimeError("no engine root registered")

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", _raise)

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(None)

        assert path == VENDORED_SCHEMAS_DIR
        assert rung == SCHEMAS_DIR_RUNG_MODULE_RELATIVE
        assert reason is not None
        assert reason.startswith(DEGRADE_REASON_RESOLVER_RAISED)
        assert "RuntimeError" in reason

    def test_unregistered_source_root_is_distinguished_as_operator_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: None)

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(None)

        assert path == VENDORED_SCHEMAS_DIR
        assert rung == SCHEMAS_DIR_RUNG_MODULE_RELATIVE
        assert reason == DEGRADE_REASON_SOURCE_ROOT_UNREGISTERED

    def test_absent_resolved_directory_is_distinguished_as_a_broken_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"
        source_root = tmp_path / "source-without-schemas"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: str(source_root))

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(None)

        assert path == VENDORED_SCHEMAS_DIR
        assert rung == SCHEMAS_DIR_RUNG_MODULE_RELATIVE
        assert reason is not None
        assert reason.startswith(DEGRADE_REASON_SOURCE_DIR_ABSENT)

    def test_not_a_mirror_is_not_a_degrade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Rung 2 does not apply at all here — module-relative is the correct
        # answer, not a fallback from anything, so this must NOT be reported
        # as a degrade (distinguishing "not applicable" from "failed").
        live_root = tmp_path / "live-working-tree"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(live_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: False)

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(None)

        assert path == VENDORED_SCHEMAS_DIR
        assert rung == SCHEMAS_DIR_RUNG_MODULE_RELATIVE
        assert reason is None

    def test_mirror_with_existing_source_dir_has_no_degrade_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = tmp_path / "mirror"
        source_root = tmp_path / "source"
        source_schemas = source_root / "coordinator_core" / "frontmatter" / "schemas"
        source_schemas.mkdir(parents=True)

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: str(source_root))

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(None)

        assert path == source_schemas
        assert rung == SCHEMAS_DIR_RUNG_ENGINE_SOURCE
        assert reason is None

    def test_explicit_schemas_dir_carries_no_degrade_reason(self, tmp_path: Path) -> None:
        explicit = tmp_path / "explicit-schemas"
        explicit.mkdir()

        path, rung, reason = _resolve_scan_schemas_dir_with_reason(explicit)

        assert path == explicit
        assert reason is None

    def test_thin_wrapper_still_returns_only_the_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `_resolve_scan_schemas_dir`'s own signature/behaviour stays exactly
        # as `TestResolveScanSchemasDir` pins it — this is a redundant
        # cross-check, not a replacement for that class.
        def _raise() -> str:
            raise RuntimeError("boom")

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", _raise)

        assert _resolve_scan_schemas_dir(None) == VENDORED_SCHEMAS_DIR


class TestScanReportsSchemasDirDegrade:
    """The rung-2 fallthrough surfaced through `_scan`'s (and therefore
    `scan_vendored_schema_drift`'s) returned report — the second half of the
    Y4 fix: a consumer reading only the top-level report must be able to
    tell "compared against source" from "fell back to the mirror's own
    copies" apart, per the same bug row.
    """

    def test_report_carries_rung_and_degrade_reason_on_fallthrough(
        self, fake_doe: Path, vendored_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mirror_root = fake_doe.parent / "mirror"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(mirror_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: True)
        monkeypatch.setattr(schema_drift_watch, "engine_source_root", lambda: None)

        # schemas_dir intentionally omitted (None) — forcing the scan through
        # its own internal resolver instead of rung 1.
        report = scan_vendored_schema_drift(doe_repo_path=fake_doe, schemas_dir=None)

        assert report["schemas_dir_rung"] == SCHEMAS_DIR_RUNG_MODULE_RELATIVE
        assert report["schemas_dir_degrade_reason"] == DEGRADE_REASON_SOURCE_ROOT_UNREGISTERED
        assert "Compared against the mirror's own vendored copies" in report["summary"]

    def test_report_carries_no_degrade_reason_when_not_a_mirror(
        self, fake_doe: Path, vendored_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live_root = fake_doe.parent / "live-working-tree"

        monkeypatch.setattr(schema_drift_watch, "coordinator_engine_root", lambda: str(live_root))
        monkeypatch.setattr(schema_drift_watch, "is_published_engine_mirror", lambda root: False)

        report = scan_vendored_schema_drift(
            doe_repo_path=fake_doe, schemas_dir=vendored_dir
        )

        # An explicit schemas_dir is rung 1 (wins outright) — assert the
        # no-degrade case via the un-degraded field values rather than
        # depending on which rung answered.
        assert report["schemas_dir_degrade_reason"] is None

    def test_explicit_schemas_dir_reports_no_degrade(
        self, fake_doe: Path, vendored_dir: Path
    ) -> None:
        report = scan_vendored_schema_drift(doe_repo_path=fake_doe, schemas_dir=vendored_dir)

        assert report["status"] == STATUS_MATCH
        assert report["schemas_dir_rung"] is not None
        assert report["schemas_dir_degrade_reason"] is None


class TestScanIndeterminateForPublishScrubbedCopies:
    """A stamped build's own vendored copies are publish-scrubbed — a byte
    comparison against upstream HEAD is invalid by construction, so `_scan`
    must report INDETERMINATE without even attempting the comparison (zero
    git spawns). C2 of docs/plans/2026-09-11-boundary-identifiers-survive-publish.md.
    """

    def _stamped_root(self, tmp_path: Path) -> Path:
        root = tmp_path / "stamped-build"
        schemas_dir = root / "coordinator_core" / "frontmatter" / "schemas"
        schemas_dir.mkdir(parents=True)
        (schemas_dir / "x.schema.json").write_text(
            json.dumps({"type": "object"}), encoding="utf-8"
        )
        (root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
        return schemas_dir

    def test_stamped_dir_reports_indeterminate_without_calling_batch(
        self, fake_doe: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        schemas_dir = self._stamped_root(tmp_path)

        def _boom(*args, **kwargs):
            raise AssertionError(
                "check_schema_drift_advisory_batch must not be called for a "
                "stamped build's publish-scrubbed vendored copies"
            )

        monkeypatch.setattr(schema_drift_watch, "check_schema_drift_advisory_batch", _boom)

        report = scan_vendored_schema_drift(doe_repo_path=fake_doe, schemas_dir=schemas_dir)

        assert report["status"] == STATUS_INDETERMINATE
        assert report["drifted"] == []
        assert report["matched"] == []
        assert len(report["indeterminate"]) == 1
        assert report["indeterminate"][0]["schema"] == "x.schema.json"

    def test_unstamped_twin_gives_existing_behaviour(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "unstamped-checkout"
        schemas_dir = root / "coordinator_core" / "frontmatter" / "schemas"
        schemas_dir.mkdir(parents=True)
        (schemas_dir / "x.schema.json").write_text(
            json.dumps({"type": "object"}), encoding="utf-8"
        )
        # No _engine_stamp file written — this is the unstamped twin.

        report = scan_vendored_schema_drift(doe_repo_path=fake_doe, schemas_dir=schemas_dir)

        assert report["status"] != STATUS_INDETERMINATE or not any(
            "publish-scrubbed" in d["detail"] for d in report["indeterminate"]
        )
