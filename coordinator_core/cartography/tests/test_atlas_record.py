
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.cartography.atlas_record import (
    ATLAS_UNREADABLE,
    RecordedAtlas,
    count_recorded_mapping,
    expand_recorded_mapping,
    is_source_candidate,
    load_recorded_atlas,
    mapped_path_prefixes,
    parse_recorded_atlas,
    recorded_system_for_path,
)

_FIXTURE_FILE_INDEX = """\
---
last_mapped: 2026-08-06
---

# File index

## Directory → system

### cartography — atlas tooling

`coordinator_core/cartography/`

### emit-engine — emit

`coordinator_core/ops/emit/`

### guards — guard bodies

`coordinator_core/environment_story/`

### assemblers — pickup and completion

`coordinator_core/learn_lessons_pipeline/`

### source-hygiene — hygiene

`coordinator_core/attribution/` `coordinator_core/commenting/`
`coordinator_core/comment_strip/` `coordinator_core/source_edit_gate/`

### perforce-vcs — p4

`coordinator_core/p4/`

### workflow-watch — watch

`coordinator_core/workflow_watch/`

### The remaining systems

| System | Directories | Files | Lines |
|---|---|---|---|
| support-libraries | `coordinator_core/conservatism/`, `coordinator_core/docindex/`, `coordinator_core/updatedocs/` | 3 | 30 |
| group-em | `coordinator_core/group_em/` | 1 | 10 |
| housekeeping | `coordinator_core/housekeeping/` | 1 | 10 |
| review-trail | `coordinator_core/review_trail/` | 1 | 10 |
"""


@pytest.fixture(scope="module")
def real_atlas(tmp_path_factory: pytest.TempPathFactory) -> RecordedAtlas:
    root = tmp_path_factory.mktemp("atlas_root")
    index = root / "docs" / "architecture" / "file-index.md"
    index.parent.mkdir(parents=True)
    index.write_text(_FIXTURE_FILE_INDEX, encoding="utf-8")
    atlas = load_recorded_atlas(root)
    assert atlas.error is None
    return atlas


@pytest.mark.parametrize(
    "relpath,expected",
    [
        ("coordinator_core/ipc.py", True),
        ("coordinator_core/ops/emit/foo.js", True),
        ("archive/x.py", False),
        ("tasks/x.py", False),
        ("dist/x.py", False),
        ("pip/x.py", False),
        ("docs/research/x.py", False),
        ("docs/plans/2026-08-30-x.falsifier.py", False),
        ("docs/problems/2026-08-27-x-repro.py", False),
        ("setup/dist/publish-repo-setup/install.py", False),
        (".github/scripts/publish_cockpit_contract.py", True),
        ("coordinator_core/conftest.py", False),
        ("coordinator_core/test_foo.py", False),
        ("coordinator_core/foo_test.py", False),
        ("coordinator_core/foo.test.js", False),
        ("coordinator_core/cartography/tests/test_atlas_record.py", False),
        ("coordinator_core/cartography/tests/helpers.py", False),
        ("coordinator_core/foo.txt", False),
        ("coordinator_core/foo.md", False),
        ("README.md", False),
    ],
)
def test_is_source_candidate(relpath: str, expected: bool) -> None:
    assert is_source_candidate(relpath) is expected


def test_ordered_prefix_atlas_uses_its_own_rules_and_file_scope(tmp_path: Path) -> None:
    index = tmp_path / "docs" / "architecture" / "file-index.md"
    index.parent.mkdir(parents=True)
    index.write_text(
        "## Directory → system rules\n\n"
        "| # | prefix | system |\n"
        "|---|--------|--------|\n"
        "| 1 | `coordinator/hooks/` | hooks |\n"
        "| 2 | `coordinator/lib/` | lib-resolution |\n"
        "| 3 | `coordinator/` | other |\n"
        "\n## Files\n",
        encoding="utf-8",
    )
    atlas = load_recorded_atlas(tmp_path)
    assert atlas.error is None
    assert recorded_system_for_path("coordinator/lib/", atlas) == "lib-resolution"
    assert recorded_system_for_path("coordinator-content-repo:coordinator/hooks/", atlas) == "hooks"
    assert expand_recorded_mapping(
        ["coordinator/hooks/boot.ps1", "coordinator/lib/setup.md", "coordinator/lib/test/helper.py",
         "coordinator/dist/x.py", "coordinator/lib/.ignored", "coordinator_core/ops/foo.py"], atlas,
    ).by_system == {
        "hooks": ("coordinator/hooks/boot.ps1",),
        "lib-resolution": ("coordinator/lib/setup.md",),
    }


def test_rule4_wins_over_rule9_emit_engine(real_atlas: RecordedAtlas) -> None:
    assert (
        recorded_system_for_path("coordinator_core/ops/emit/sections/_shared.py", real_atlas)
        == "emit-engine"
    )


@pytest.mark.parametrize(
    "relpath,system",
    [
        ("coordinator_core/ops/dispatch_emit/x.py", "dispatch-emit"),
        ("coordinator_core/ops/dispatch_emit/sub/x.py", "dispatch-emit"),
        ("coordinator_core/ops/dispatch_emit_other.py", "ops-flat"),
        ("coordinator_core/ops/docgen/x.py", "docgen"),
        ("coordinator_core/ops/memo/x.py", "ops-flat"),
    ],
)
def test_dispatch_emit_has_its_own_system(real_atlas: RecordedAtlas, relpath: str, system: str) -> None:
    assert recorded_system_for_path(relpath, real_atlas) == system


def test_mapped_path_prefixes_cover_every_rule_without_nesting(real_atlas: RecordedAtlas) -> None:
    assert mapped_path_prefixes(real_atlas) == (
        ".github/scripts", "bin", "coordinator", "coordinator_core", "crates", "drive_root_write_guard.py", "hooks-module",
        "proof", "scripts",
    )


def test_parse_recorded_atlas_reads_crlf_text_like_the_working_copy(real_atlas: RecordedAtlas) -> None:
    page = "---\r\nsystem: cartography\r\nfiles: 4\r\n---\r\n"
    atlas = parse_recorded_atlas(_FIXTURE_FILE_INDEX.replace("\n", "\r\n"), [page, "no frontmatter"])
    assert (atlas.error, atlas.rules, atlas.package_systems) == (None, real_atlas.rules, real_atlas.package_systems)
    assert atlas.system_files == {"cartography": 4}


def test_rule9_ops_flat_fallback(real_atlas: RecordedAtlas) -> None:
    assert (
        recorded_system_for_path("coordinator_core/ops/some_flat_op.py", real_atlas)
        == "ops-flat"
    )


def test_rule11_assemblers_suffix(real_atlas: RecordedAtlas) -> None:
    assert (
        recorded_system_for_path("coordinator_core/pickup_assemble/x.py", real_atlas)
        == "assemblers"
    )
    assert (
        recorded_system_for_path("coordinator_core/workstream_complete/y.py", real_atlas)
        == "assemblers"
    )


def test_rule12_engine_runtime_flat_top_level(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("coordinator_core/ipc.py", real_atlas) == "engine-runtime"


def test_rule1_state_not_a_system(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("state/audits/x.py", real_atlas) is None


def test_rule2_operator_cli(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("coordinator/bin/foo.py", real_atlas) == "operator-cli"
    assert recorded_system_for_path("bin/foo.py", real_atlas) == "operator-cli"


def test_rule3_install_substrate(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("scripts/setup.py", real_atlas) == "install-substrate"


def test_rule10_package_table(real_atlas: RecordedAtlas) -> None:
    assert (
        recorded_system_for_path("coordinator_core/cartography/atlas_record.py", real_atlas)
        == "cartography"
    )


def test_uncatalogued_when_no_rule_covers(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("coordinator_core/some_new_pkg/x.py", real_atlas) is None


def test_rule10_covers_group_em_housekeeping_review_trail(real_atlas: RecordedAtlas) -> None:
    assert recorded_system_for_path("coordinator_core/group_em/watch.py", real_atlas) is not None
    assert (
        recorded_system_for_path("coordinator_core/housekeeping/cycle.py", real_atlas)
        is not None
    )
    assert (
        recorded_system_for_path("coordinator_core/review_trail/records.py", real_atlas)
        is not None
    )


def test_load_recorded_atlas_fixture(real_atlas: RecordedAtlas) -> None:
    assert real_atlas.rules
    assert real_atlas.last_mapped == "2026-08-06"
    assert real_atlas.package_systems["cartography"] == "cartography"


def test_load_recorded_atlas_missing(tmp_path: Path) -> None:
    atlas = load_recorded_atlas(tmp_path)
    assert atlas.error == ATLAS_UNREADABLE
    assert atlas.error_detail
    assert atlas.rules == ()
    assert atlas.package_systems == {}
    assert atlas.system_files == {}
    assert atlas.last_mapped is None


def test_expand_recorded_mapping_small_list(real_atlas: RecordedAtlas) -> None:
    tracked = [
        "coordinator_core/cartography/atlas_record.py",
        "coordinator_core/some_new_pkg/x.py",
        "archive/should_be_excluded.py",
    ]
    expansion = expand_recorded_mapping(tracked, real_atlas)

    assert expansion.by_system.get("cartography") == (
        "coordinator_core/cartography/atlas_record.py",
    )
    assert "coordinator_core/some_new_pkg/x.py" in expansion.uncatalogued
    assert "archive/should_be_excluded.py" not in expansion.uncatalogued
    for paths in expansion.by_system.values():
        assert "archive/should_be_excluded.py" not in paths
    assert expansion.considered_count == 2


def test_count_recorded_mapping_equals_the_expansion(real_atlas: RecordedAtlas) -> None:
    directories = [
        "", "coordinator", "bin", "scripts", ".github/scripts", "coordinator_core",
        "coordinator_core/ops", "coordinator_core/ops/dispatch_emit", "coordinator_core/p4",
        "coordinator_core/group_em/deep", "coordinator_core/x_assemble", "coordinator_core/unmapped",
        "coordinator_core/ops/tests", "archive", "docs/plans", "setup/dist", "state/x", "tests",
    ]
    names = [
        "a.py", "b.py", "a.js", "test_a.py", "a_test.py", "conftest.py", "a.test.js",
        "scratch_a.py", "drive_root_write_guard.py", "a.md", "tests",
    ]
    tracked = [f"{d}/{n}" if d else n for d in directories for n in names]
    tracked += ["coordinator_core\\p4\\win.py", "/scripts/lead.py"]

    expansion = expand_recorded_mapping(tracked, real_atlas)

    counts = count_recorded_mapping(tracked, real_atlas)

    assert counts == {system: len(paths) for system, paths in expansion.by_system.items()}
    assert counts["dispatch-emit"] == 4


def test_rule13_github_scripts_contract_schemas(real_atlas: RecordedAtlas) -> None:
    assert (
        recorded_system_for_path(".github/scripts/publish_cockpit_contract.py", real_atlas)
        == "contract-schemas"
    )


@pytest.mark.parametrize(
    "relpath,system",
    [
        ("coordinator_core/attribution/detector.py", "source-hygiene"),
        ("coordinator_core/commenting/detector.py", "source-hygiene"),
        ("coordinator_core/comment_strip/engine.py", "source-hygiene"),
        ("coordinator_core/source_edit_gate/gate.py", "source-hygiene"),
        ("coordinator_core/p4/register.py", "perforce-vcs"),
        ("coordinator_core/workflow_watch/tail.py", "workflow-watch"),
        ("coordinator_core/conservatism/verify.py", "support-libraries"),
        ("coordinator_core/docindex/spec.py", "support-libraries"),
        ("coordinator_core/updatedocs/directory_md.py", "support-libraries"),
        ("coordinator_core/environment_story/story.py", "guards"),
        ("coordinator_core/learn_lessons_pipeline/apply.py", "assemblers"),
    ],
)
def test_rule10_second_wave_packages(
    real_atlas: RecordedAtlas, relpath: str, system: str
) -> None:
    assert recorded_system_for_path(relpath, real_atlas) == system
