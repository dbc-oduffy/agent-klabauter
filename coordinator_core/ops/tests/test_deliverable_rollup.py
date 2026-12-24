"""
coordinator_core.ops.tests.test_deliverable_rollup

Tests for the deliverable.rollup COMPUTE_ONLY op (AC7).

Coverage:
  (i)   resolvable_single_artifact  — one plan with deliverable_id + non-null initiative FK
                                      resolving to a real state/initiatives/<id>.yaml entry;
                                      advances_initiatives has that initiative.
  (ii)  multi_artifact_aggregate    — two plans share the same deliverable_id; each carries a
                                      (possibly different) initiative FK; advances_initiatives is
                                      the UNION/aggregate across both (NOT omit). Per AC3 the
                                      expected grain is one-deliverable→many-artifacts; omit-on-multi
                                      is a category error here.
  (iii) edge_unresolvable_omitted   — one artifact has a null initiative FK; that edge is omitted;
                                      advances_initiatives is empty (safe-null for that artifact).
  (iv)  unknown_deliverable         — deliverable_id present in params but no artifact carries it;
                                      artifacts_matched=0, advances_initiatives=[], no error.
  (v)   malformed_deliverable_id    — '../', absolute path ('/etc/passwd'), embedded null byte;
                                      the wire token is NEVER used as a filesystem path component;
                                      returns safe-empty, NOT an error.
  (vi)  compute_only_no_write       — invoking the handler on a fixture worktree writes no file
                                      anywhere under the worktree; the tmp_path tree is unchanged
                                      after the call.

Fixture shape: production-shaped YAML-fenced Markdown files (---...---) mirroring the real
plan/handoff frontmatter format.  Initiatives are minimal YAML files (label + status).

Spec backlink: pln-agent-klabauter-deliverable-spine-fact--cd004e § AC7
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import unittest.mock
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

import coordinator_core.ops.deliverable_rollup as _rollup_mod
from coordinator_core.testing import git_setup
from coordinator_core.ops.deliverable_rollup import _handler, _scan_artifacts_by_deliverable_id
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


class RollupRepo:
    """Wrapper around a temporary git repository for deliverable.rollup op tests.

    The handler is COMPUTE_ONLY and performs zero git operations, so this repo
    needs only:
      - a .git directory (so common_dir.parent == worktree root)
      - docs/plans/, state/handoffs/, state/initiatives/ as needed

    Usage::

        def test_something(rollup_repo):
            rollup_repo.write_plan("p1.md", deliverable_id="dlv-x", initiative="init-1")
            rollup_repo.write_initiative("init-1", label="Initiative One", status="active")
            result = _handler({"deliverable_id": "dlv-x"}, repo_root=rollup_repo.common_dir)
            assert result["artifacts_matched"] == 1
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def common_dir(self) -> Path:
        return (self.root / ".git").resolve()


    def write_plan(
        self,
        name: str,
        *,
        deliverable_id: Optional[str] = None,
        initiative: Optional[str] = None,
        title: str = "Test Plan",
    ) -> Path:
        path = self.root / "docs" / "plans" / name
        path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f'title: "{title}"',
            "created: 2026-07-06",
            "status: draft",
        ]
        if deliverable_id is not None:
            lines.append(f"deliverable_id: {deliverable_id}")
        if initiative is not None:
            if initiative == "null":
                lines.append("initiative: null")
            else:
                lines.append(f"initiative: {initiative}")
        else:
            lines.append("initiative: null")

        fm_body = "\n".join(lines)
        content = f"---\n{fm_body}\n---\n\n# {title}\n\nBody.\n"
        path.write_text(content, encoding="utf-8")
        return path

    def write_handoff(
        self,
        name: str,
        *,
        deliverable_id: Optional[str] = None,
        initiative: Optional[str] = None,
        title: str = "Test Handoff",
    ) -> Path:
        path = self.root / "state" / "handoffs" / name
        path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f'title: "{title}"',
            "created: 2026-07-06",
            "branch: work/test/2026-07-06",
            "status: open",
        ]
        if deliverable_id is not None:
            lines.append(f"deliverable_id: {deliverable_id}")
        if initiative is not None:
            if initiative == "null":
                lines.append("initiative: null")
            else:
                lines.append(f"initiative: {initiative}")
        else:
            lines.append("initiative: null")

        fm_body = "\n".join(lines)
        content = f"---\n{fm_body}\n---\n\n# {title}\n\nBody.\n"
        path.write_text(content, encoding="utf-8")
        return path

    def write_archive_handoff(
        self,
        subdir: str,
        name: str,
        *,
        deliverable_id: Optional[str] = None,
        initiative: Optional[str] = None,
        title: str = "Test Archive Handoff",
    ) -> Path:
        path = self.root / "archive" / "handoffs" / subdir / name
        path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f'title: "{title}"',
            "created: 2026-07-01",
            "branch: work/test/2026-07-01",
            "status: archived",
        ]
        if deliverable_id is not None:
            lines.append(f"deliverable_id: {deliverable_id}")
        if initiative is not None:
            if initiative == "null":
                lines.append("initiative: null")
            else:
                lines.append(f"initiative: {initiative}")
        else:
            lines.append("initiative: null")

        fm_body = "\n".join(lines)
        content = f"---\n{fm_body}\n---\n\n# {title}\n\nBody.\n"
        path.write_text(content, encoding="utf-8")
        return path

    def write_archive_spec(
        self,
        subdir: str,
        name: str,
        *,
        deliverable_id: Optional[str] = None,
        initiative: Optional[str] = None,
        title: str = "Test Archive Spec",
    ) -> Path:
        path = self.root / "archive" / "specs" / subdir / name
        path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f'title: "{title}"',
            "created: 2026-07-01",
            "status: implemented",
        ]
        if deliverable_id is not None:
            lines.append(f"deliverable_id: {deliverable_id}")
        if initiative is not None:
            if initiative == "null":
                lines.append("initiative: null")
            else:
                lines.append(f"initiative: {initiative}")
        else:
            lines.append("initiative: null")

        fm_body = "\n".join(lines)
        content = f"---\n{fm_body}\n---\n\n# {title}\n\nBody.\n"
        path.write_text(content, encoding="utf-8")
        return path

    def write_initiative(
        self,
        initiative_id: str,
        *,
        label: str = "Test Initiative",
        status: str = "active",
    ) -> Path:
        path = self.root / "state" / "initiatives" / f"{initiative_id}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        content = f"label: {label!r}\nstatus: {status!r}\n"
        path.write_text(content, encoding="utf-8")
        return path

    def write_sizing(
        self,
        name: str,
        *,
        deliverable_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        intent: str = "Test sizing intent.",
    ) -> Path:
        path = self.root / "state" / "sizings" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f'intent: "{intent}"', "schema: sizing-object"]
        if deliverable_id is not None:
            lines.append(f"deliverable_id: {deliverable_id}")
        if plan_id is not None:
            lines.append(f"plan_id: {plan_id}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def snapshot_paths(self) -> set:
        """Return the set of all file paths currently present under self.root.

        Used by the COMPUTE_ONLY no-write assertion (case vi): call before and
        after the handler and assert the sets are equal.
        """
        return {str(p) for p in self.root.rglob("*") if p.is_file()}


@pytest.fixture
def rollup_repo(tmp_path) -> RollupRepo:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    def _git(*args: str) -> None:
        git_setup.run(
            ["git"] + list(args),
            cwd=str(repo_root),
            capture_output=True,
            check=True,
            **no_console_creationflags(),
        )

    _git("init", "-b", "main")
    _git("config", "user.email", "rollup-test@agent-klabauter.test")
    _git("config", "user.name", "Rollup Test")
    _git("config", "commit.gpgsign", "false")

    return RollupRepo(repo_root)


@pytest.fixture(autouse=True)
def _reset_central_root_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the module-level memoization globals before (and after) each test.

    Without this fixture, a test that resolves the central root would cache the result
    in _RESOLVED_CENTRAL_ROOT / _CENTRAL_ROOT_RESOLVED, causing subsequent tests to skip
    the resolution branch entirely — producing false passes or false failures depending
    on fixture order.

    The fixture also:
    - Unsets AGENT_KLABAUTER_ROOT so existing tests use worktree-local fallback by default
      (matching the pre-C1 behaviour: tests that write initiatives into rollup_repo.root
      must resolve from there, not from a stale or ambient AGENT_KLABAUTER_ROOT).
    - Patches _machine_local_get to return None, suppressing the registry subprocess
      for tests that do not need central resolution.  Individual tests that need a
      non-None registry result override this with their own monkeypatch/mock.
    """
    _rollup_mod._reset_central_root_cache()

    # COORDINATOR_ENGINE_ROOT is the live var name (the AGENT_KLABAUTER_ROOT -> COORDINATOR_ENGINE_ROOT
    # dual-read window is closed; coordinator_engine_root_env() answers from the new name only).
    # Both are cleared so a process-level COORDINATOR_ENGINE_ROOT (e.g. set by this host's own
    # install/session environment) cannot leak into a test expecting worktree-local fallback.
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", lambda key: None)

    yield

    _rollup_mod._reset_central_root_cache()


def _assert_schema(result: dict, deliverable_id: str) -> None:
    assert result["deliverable_id"] == deliverable_id
    assert result["resolution_mode"] == "direct"
    assert isinstance(result["artifacts_matched"], int)
    assert isinstance(result["advances_initiatives"], list)
    for entry in result["advances_initiatives"]:
        assert "id" in entry
        assert "label" in entry
        assert "status" in entry
    assert isinstance(result["scan_incomplete"], bool)


def test_resolvable_single_artifact(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-my-feature.md",
        deliverable_id="dlv-single-a",
        initiative="agent-klabauter-strangler",
    )
    rollup_repo.write_initiative(
        "agent-klabauter-strangler",
        label="Agent-Klabauter Strangler Initiative",
        status="active",
    )

    result = _handler(
        {"deliverable_id": "dlv-single-a"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-single-a")
    assert result["artifacts_matched"] == 1
    assert len(result["advances_initiatives"]) == 1
    entry = result["advances_initiatives"][0]
    assert entry["id"] == "agent-klabauter-strangler"
    assert entry["label"] == "Agent-Klabauter Strangler Initiative"
    assert entry["status"] == "active"


def test_multi_artifact_aggregate_union(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-feature-plan.md",
        deliverable_id="dlv-multi-b",
        initiative="init-alpha",
    )
    rollup_repo.write_plan(
        "2026-07-06-feature-handoff.md",
        deliverable_id="dlv-multi-b",
        initiative="init-beta",
    )
    rollup_repo.write_initiative("init-alpha", label="Alpha Initiative", status="active")
    rollup_repo.write_initiative("init-beta", label="Beta Initiative", status="planned")

    result = _handler(
        {"deliverable_id": "dlv-multi-b"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-multi-b")
    assert result["artifacts_matched"] == 2
    initiative_ids = {e["id"] for e in result["advances_initiatives"]}
    assert initiative_ids == {"init-alpha", "init-beta"}


def test_multi_artifact_deduplication(rollup_repo: RollupRepo) -> None:
    for suffix in ("a", "b", "c"):
        rollup_repo.write_plan(
            f"2026-07-06-plan-{suffix}.md",
            deliverable_id="dlv-dedup-c",
            initiative="shared-init",
        )
    rollup_repo.write_initiative("shared-init", label="Shared Initiative", status="active")

    result = _handler(
        {"deliverable_id": "dlv-dedup-c"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-dedup-c")
    assert result["artifacts_matched"] == 3
    assert len(result["advances_initiatives"]) == 1
    assert result["advances_initiatives"][0]["id"] == "shared-init"


def test_null_initiative_fk_omitted(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-no-initiative.md",
        deliverable_id="dlv-null-fk-d",
        initiative="null",
    )

    result = _handler(
        {"deliverable_id": "dlv-null-fk-d"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-null-fk-d")
    assert result["artifacts_matched"] == 1
    assert result["advances_initiatives"] == []


def test_unresolvable_fk_omitted(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-dangling-init.md",
        deliverable_id="dlv-dangling-e",
        initiative="nonexistent-init",
    )

    result = _handler(
        {"deliverable_id": "dlv-dangling-e"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-dangling-e")
    assert result["artifacts_matched"] == 1
    assert result["advances_initiatives"] == []


def test_mixed_null_and_resolvable_fks(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-plan-null.md",
        deliverable_id="dlv-mixed-f",
        initiative="null",
    )
    rollup_repo.write_plan(
        "2026-07-06-plan-real.md",
        deliverable_id="dlv-mixed-f",
        initiative="real-init",
    )
    rollup_repo.write_initiative("real-init", label="Real Initiative", status="active")

    result = _handler(
        {"deliverable_id": "dlv-mixed-f"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-mixed-f")
    assert result["artifacts_matched"] == 2
    assert len(result["advances_initiatives"]) == 1
    assert result["advances_initiatives"][0]["id"] == "real-init"


def test_unknown_deliverable_id(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-other.md",
        deliverable_id="dlv-other",
        initiative="init-other",
    )
    rollup_repo.write_initiative("init-other", label="Other", status="active")

    result = _handler(
        {"deliverable_id": "dlv-completely-unknown"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-completely-unknown")
    assert result["artifacts_matched"] == 0
    assert result["advances_initiatives"] == []


def test_absent_deliverable_id_param(rollup_repo: RollupRepo) -> None:
    result = _handler({}, repo_root=rollup_repo.common_dir)

    assert result["deliverable_id"] == ""
    assert result["resolution_mode"] == "direct"
    assert result["artifacts_matched"] == 0
    assert result["advances_initiatives"] == []


def test_none_repo_root_returns_safe_empty() -> None:
    result = _handler({"deliverable_id": "dlv-no-repo"}, repo_root=None)

    _assert_schema(result, "dlv-no-repo")
    assert result["artifacts_matched"] == 0
    assert result["advances_initiatives"] == []


@pytest.mark.parametrize(
    "malformed_id",
    [
        "../../../etc/passwd",
        "../../state/initiatives/sneaky",
        "/etc/passwd",
        "/absolute/path/attempt",
        "../",
        "dlv-null\x00byte",
        "../dlv-real",
        "",
        "   ",
    ],
)
def test_malformed_deliverable_id_safe_empty(
    rollup_repo: RollupRepo, malformed_id: str
) -> None:
    result = _handler(
        {"deliverable_id": malformed_id},
        repo_root=rollup_repo.common_dir,
    )

    assert result["resolution_mode"] == "direct"
    assert result["artifacts_matched"] == 0
    assert isinstance(result["advances_initiatives"], list)
    assert result["advances_initiatives"] == []


# ---------------------------------------------------------------------------
# (vi) COMPUTE_ONLY no-write assertion
# ---------------------------------------------------------------------------


def test_compute_only_no_write(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-compute-only.md",
        deliverable_id="dlv-compute-g",
        initiative="init-g",
    )
    rollup_repo.write_initiative("init-g", label="G Initiative", status="active")

    before = rollup_repo.snapshot_paths()

    result = _handler(
        {"deliverable_id": "dlv-compute-g"},
        repo_root=rollup_repo.common_dir,
    )

    after = rollup_repo.snapshot_paths()

    assert result["artifacts_matched"] == 1
    assert len(result["advances_initiatives"]) == 1

    assert after == before, (
        f"Handler wrote unexpected files: {after - before}; "
        f"missing files: {before - after}"
    )


def test_compute_only_no_write_empty_result(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan("2026-07-06-background.md", deliverable_id="dlv-bg")

    before = rollup_repo.snapshot_paths()

    _handler(
        {"deliverable_id": "dlv-not-present"},
        repo_root=rollup_repo.common_dir,
    )

    after = rollup_repo.snapshot_paths()
    assert after == before


def test_handoff_scan_path(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_handoff(
        "2026-07-06-handoff-scan-test.md",
        deliverable_id="dlv-handoff-scan",
        initiative="init-handoff-h",
    )
    rollup_repo.write_initiative("init-handoff-h", label="Handoff Initiative", status="active")

    result = _handler(
        {"deliverable_id": "dlv-handoff-scan"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-handoff-scan")
    assert result["artifacts_matched"] == 1
    initiative_ids = {e["id"] for e in result["advances_initiatives"]}
    assert "init-handoff-h" in initiative_ids


def test_archive_handoff_scan_path(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_archive_handoff(
        "2026-07/",
        "2026-07-01-archived-handoff.md",
        deliverable_id="dlv-archive-scan",
        initiative="init-archive-i",
    )
    rollup_repo.write_initiative("init-archive-i", label="Archive Initiative", status="done")

    result = _handler(
        {"deliverable_id": "dlv-archive-scan"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-archive-scan")
    assert result["artifacts_matched"] == 1
    initiative_ids = {e["id"] for e in result["advances_initiatives"]}
    assert "init-archive-i" in initiative_ids


def test_archive_specs_scan_path_deliverable_id_only_under_archive_specs(
    rollup_repo: RollupRepo,
) -> None:
    rollup_repo.write_archive_spec(
        "2026-08",
        "2026-08-01-archived-plan.md",
        deliverable_id="dlv-archived-spec-only",
        initiative="init-archived-spec",
    )
    rollup_repo.write_initiative(
        "init-archived-spec", label="Archived Spec Initiative", status="active"
    )

    result = _handler(
        {"deliverable_id": "dlv-archived-spec-only"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-archived-spec-only")
    assert result["artifacts_matched"] == 1
    initiative_ids = {e["id"] for e in result["advances_initiatives"]}
    assert "init-archived-spec" in initiative_ids


def test_traversal_guard_in_initiative_id(rollup_repo: RollupRepo) -> None:
    plan_path = rollup_repo.root / "docs" / "plans" / "2026-07-06-traversal-test.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "---\n"
        "title: traversal test\n"
        "created: 2026-07-06\n"
        "status: draft\n"
        "deliverable_id: dlv-traversal-guard\n"
        "initiative: ../../evil\n"
        "---\n\n# traversal test\n\nBody.\n"
    )
    plan_path.write_text(content, encoding="utf-8")


    result = _handler(
        {"deliverable_id": "dlv-traversal-guard"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-traversal-guard")
    assert result["artifacts_matched"] == 1
    assert result["advances_initiatives"] == []


# ---------------------------------------------------------------------------
# (x) AC1 — central resolution via AGENT_KLABAUTER_ROOT env
# ---------------------------------------------------------------------------


def test_ac1_central_resolve_via_agent_klabauter_root_env(
    rollup_repo: RollupRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: AGENT_KLABAUTER_ROOT set to a tree with state/initiatives/<fk>.yaml; DoE-style scan
    worktree has NO local state/initiatives/ — advances_initiatives still resolves the FK
    from the central (AGENT_KLABAUTER_ROOT) tree.

    This is the primary failure mode fixed by C1: DoE deliverables with a complete FK
    population return advances_initiatives=[] when the entity lives only centrally.
    """
    central_root = tmp_path / "agent-klabauter-central"
    central_initiatives = central_root / "state" / "initiatives"
    central_initiatives.mkdir(parents=True)
    (central_initiatives / "fleet-deliverable-spine.yaml").write_text(
        "label: 'Fleet Deliverable Spine'\nstatus: 'active'\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(central_root))

    rollup_repo.write_plan(
        "2026-07-06-doe-deliverable.md",
        deliverable_id="dlv-doe-central-ac1",
        initiative="fleet-deliverable-spine",
    )
    # Intentionally do NOT call rollup_repo.write_initiative(...) —
    # the initiative entity lives only in the central (AGENT_KLABAUTER_ROOT) tree.

    result = _handler(
        {"deliverable_id": "dlv-doe-central-ac1"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-doe-central-ac1")
    assert result["artifacts_matched"] == 1
    assert len(result["advances_initiatives"]) == 1
    entry = result["advances_initiatives"][0]
    assert entry["id"] == "fleet-deliverable-spine"
    assert entry["label"] == "Fleet Deliverable Spine"
    assert entry["status"] == "active"


# ---------------------------------------------------------------------------
# (xi) AC2 — dual-gate fallback: AGENT_KLABAUTER_ROOT unset AND registry returns None
# ---------------------------------------------------------------------------


def test_ac2_fallback_to_worktree_local_dual_gate(
    rollup_repo: RollupRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: AGENT_KLABAUTER_ROOT unset AND _machine_local_get mocked to None → resolution falls
    back to worktree-local state/initiatives/ — byte-identical to pre-C1 behaviour.

    Both gates are independently suppressed (AC2 test-seam lesson 2026-07-02-a):
    merely unsetting AGENT_KLABAUTER_ROOT on a configured machine would still resolve centrally
    via the machine-local registry and silently miss the fallback branch.
    Patching the exact module-local _machine_local_get (not queue_append's copy) is
    the correct seam; patching queue_append's copy is a no-op for this op.
    """
    # autouse fixture already: unsets AGENT_KLABAUTER_ROOT, patches _machine_local_get → None.
    # Explicitly patch again to assert the exact target and make the test self-documenting.
    with patch("coordinator_core.ops.deliverable_rollup._machine_local_get", return_value=None):
        rollup_repo.write_plan(
            "2026-07-06-local-fallback.md",
            deliverable_id="dlv-local-fallback-ac2",
            initiative="local-fallback-init",
        )
        rollup_repo.write_initiative(
            "local-fallback-init",
            label="Local Fallback Initiative",
            status="active",
        )

        result = _handler(
            {"deliverable_id": "dlv-local-fallback-ac2"},
            repo_root=rollup_repo.common_dir,
        )

    _assert_schema(result, "dlv-local-fallback-ac2")
    assert result["artifacts_matched"] == 1
    assert len(result["advances_initiatives"]) == 1
    assert result["advances_initiatives"][0]["id"] == "local-fallback-init"


# ---------------------------------------------------------------------------
# (xii) AC3 — coincident-dir case: AGENT_KLABAUTER_ROOT == scan worktree root
# ---------------------------------------------------------------------------


def test_ac3_coincident_dir_realpath_equivalence(
    rollup_repo: RollupRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: When AGENT_KLABAUTER_ROOT equals the scan worktree root (agent-klabauter's own invocation),
    the resolved initiatives_dir and worktree_root/"state"/"initiatives" compare EQUAL
    under Path.resolve() — asserting the coincident-dir claim in § Fix shape.

    This is NOT merely "an FK resolves" (which could succeed via either branch);
    it asserts the resolved *path* is the same physical directory as the worktree-local one.
    """
    from coordinator_core.ops.deliverable_rollup import _central_initiatives_dir
    from coordinator_core.ops.fleet._common import main_worktree_root

    # Point COORDINATOR_ENGINE_ROOT at the scan worktree root — the coincident case.
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(rollup_repo.root))

    worktree_root = main_worktree_root(rollup_repo.common_dir)

    resolved_dir = _central_initiatives_dir(worktree_root)
    expected_dir = worktree_root / "state" / "initiatives"

    assert resolved_dir.resolve() == expected_dir.resolve(), (
        f"Coincident-dir claim violated: resolved={resolved_dir!r}, "
        f"expected={expected_dir!r} (under Path.resolve())"
    )

    rollup_repo.write_plan(
        "2026-07-06-own-worktree.md",
        deliverable_id="dlv-own-worktree-ac3",
        initiative="own-initiative-ac3",
    )
    rollup_repo.write_initiative(
        "own-initiative-ac3",
        label="Own Worktree Initiative",
        status="active",
    )

    result = _handler(
        {"deliverable_id": "dlv-own-worktree-ac3"},
        repo_root=rollup_repo.common_dir,
    )

    _assert_schema(result, "dlv-own-worktree-ac3")
    assert result["artifacts_matched"] == 1
    assert len(result["advances_initiatives"]) == 1
    assert result["advances_initiatives"][0]["id"] == "own-initiative-ac3"


def test_agent_klabauter_root_refuses_a_root_that_is_the_published_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_rollup_mod, "_engine_source_root", lambda: None)
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", lambda key: "/repos/publish-mirror")
    monkeypatch.setattr(_rollup_mod, "_is_published_engine_mirror", lambda root: True)
    monkeypatch.setattr(_rollup_mod, "coordinator_engine_root_env", lambda _name: "")

    assert _rollup_mod._agent_klabauter_root() is None


def test_agent_klabauter_root_returns_a_live_working_tree_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_rollup_mod, "_engine_source_root", lambda: None)
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", lambda key: "/repos/agent-klabauter")
    monkeypatch.setattr(_rollup_mod, "_is_published_engine_mirror", lambda root: False)
    monkeypatch.setattr(_rollup_mod, "coordinator_engine_root_env", lambda _name: "")

    assert _rollup_mod._agent_klabauter_root() == "/repos/agent-klabauter"


def test_env_override_route_is_also_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.telemetry import op_latency

    monkeypatch.setattr(_rollup_mod, "coordinator_engine_root_env", lambda _name: "/repos/publish-mirror")
    monkeypatch.setattr(op_latency, "execution_route", lambda: op_latency.IN_PROCESS)
    monkeypatch.setattr(_rollup_mod, "_is_published_engine_mirror", lambda root: True)

    assert _rollup_mod._agent_klabauter_root() is None


def test_transform_proof_key_wins_over_a_mirror_naming_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_rollup_mod, "coordinator_engine_root_env", lambda _name: "")
    monkeypatch.setattr(_rollup_mod, "_engine_source_root", lambda: "/repos/agent-klabauter")
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", lambda key: "/repos/publish-mirror")

    assert _rollup_mod._agent_klabauter_root() == "/repos/agent-klabauter"


def test_central_initiatives_dir_falls_back_when_root_is_the_mirror(
    rollup_repo: RollupRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.deliverable_rollup import _central_initiatives_dir
    from coordinator_core.ops.fleet._common import main_worktree_root

    monkeypatch.setattr(_rollup_mod, "_engine_source_root", lambda: None)
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", lambda key: "/repos/publish-mirror")
    monkeypatch.setattr(_rollup_mod, "_is_published_engine_mirror", lambda root: True)

    worktree_root = main_worktree_root(rollup_repo.common_dir)
    resolved_dir = _central_initiatives_dir(worktree_root)
    expected_dir = worktree_root / "state" / "initiatives"

    assert resolved_dir.resolve() == expected_dir.resolve()


def test_ac4_initiatives_dir_resolved_once_per_handler_call(
    rollup_repo: RollupRepo,
) -> None:
    for i in range(4):
        rollup_repo.write_plan(
            f"2026-07-06-ac4-plan-{i}.md",
            deliverable_id="dlv-resolve-once-ac4",
            initiative=f"init-once-{i}",
        )
        rollup_repo.write_initiative(
            f"init-once-{i}",
            label=f"Initiative {i}",
            status="active",
        )

    with patch(
        "coordinator_core.ops.deliverable_rollup._central_initiatives_dir",
        wraps=_rollup_mod._central_initiatives_dir,
    ) as spy:
        result = _handler(
            {"deliverable_id": "dlv-resolve-once-ac4"},
            repo_root=rollup_repo.common_dir,
        )

    assert result["artifacts_matched"] == 4
    assert spy.call_count == 1, (
        f"_central_initiatives_dir was called {spy.call_count} times for 4 artifacts; "
        "expected exactly 1 call per handler invocation (resolve-once invariant)"
    )


def test_ac9_warn_emitted_on_unresolvable_fallback(
    rollup_repo: RollupRepo, caplog: pytest.LogCaptureFixture
) -> None:
    """AC9 (part 1): A WARN is logged (once) when the agent-klabauter central root is
    unresolvable (AGENT_KLABAUTER_ROOT unset AND registry returns None) and resolution
    falls back to worktree-local.  The WARN makes systemic misconfiguration observable.
    """
    # autouse fixture: AGENT_KLABAUTER_ROOT unset, _machine_local_get → None → fallback path.
    rollup_repo.write_plan(
        "2026-07-06-ac9-warn.md",
        deliverable_id="dlv-ac9-warn",
    )

    with caplog.at_level(logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"):
        _handler({"deliverable_id": "dlv-ac9-warn"}, repo_root=rollup_repo.common_dir)

    warn_messages = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name == "coordinator_core.ops.deliverable_rollup"
    ]
    assert warn_messages, "Expected at least one WARNING from deliverable_rollup; got none"
    assert any(
        "unresolvable" in m or "AGENT_KLABAUTER_ROOT" in m
        for m in warn_messages
    ), (
        f"Expected a WARN mentioning 'unresolvable' or 'AGENT_KLABAUTER_ROOT'; got: {warn_messages}"
    )


def test_ac9_no_warn_on_coincident_case(
    rollup_repo: RollupRepo, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """AC9 (part 2): No 'unresolvable' WARN is emitted when AGENT_KLABAUTER_ROOT is set (coincident
    case — central root resolves successfully, even though it happens to equal the worktree).

    The WARN is guarded to the unresolvable-root fallback branch only; a successful
    central resolution (step 1 or 2 in the precedence chain) must not trigger it.
    """
    # Coincident case: point COORDINATOR_ENGINE_ROOT at the scan worktree root.
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(rollup_repo.root))

    rollup_repo.write_plan(
        "2026-07-06-ac9-no-warn.md",
        deliverable_id="dlv-ac9-no-warn",
    )

    with caplog.at_level(logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"):
        _handler({"deliverable_id": "dlv-ac9-no-warn"}, repo_root=rollup_repo.common_dir)

    unresolvable_warns = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name == "coordinator_core.ops.deliverable_rollup"
        and ("unresolvable" in r.getMessage() or "machine-local registry" in r.getMessage())
    ]
    assert not unresolvable_warns, (
        f"Unexpected 'unresolvable' WARN on coincident-dir case: {unresolvable_warns}"
    )


def test_ac10_machine_local_get_memoized_across_handler_calls(
    rollup_repo: RollupRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC10: The resolved central root is memoized at module scope.  Across two handler
    calls, _machine_local_get fires at most once total — the second call hits the memo
    and skips the registry subprocess entirely.

    AGENT_KLABAUTER_ROOT is unset so the env fast-path is inactive and the registry path fires
    on the first call; the second call must return the cached result without re-invoking
    the registry subprocess.
    """
    mock_get = MagicMock(return_value=str(rollup_repo.root))
    monkeypatch.setattr(_rollup_mod, "_machine_local_get", mock_get)

    rollup_repo.write_plan(
        "2026-07-06-ac10-memo.md",
        deliverable_id="dlv-ac10-memo",
        initiative="memo-initiative",
    )
    rollup_repo.write_initiative(
        "memo-initiative",
        label="Memo Initiative",
        status="active",
    )

    result1 = _handler({"deliverable_id": "dlv-ac10-memo"}, repo_root=rollup_repo.common_dir)
    result2 = _handler({"deliverable_id": "dlv-ac10-memo"}, repo_root=rollup_repo.common_dir)

    assert result1["advances_initiatives"][0]["id"] == "memo-initiative"
    assert result2["advances_initiatives"][0]["id"] == "memo-initiative"

    assert mock_get.call_count == 1, (
        f"_machine_local_get was called {mock_get.call_count} times across two handler "
        "invocations; expected exactly 1 (first call resolves; second call uses memo — AC10)"
    )


def test_ac9_warn_fires_exactly_once_across_sequential_calls(
    rollup_repo: RollupRepo, caplog: pytest.LogCaptureFixture
) -> None:
    """AC9 (once-per-process invariant): two sequential handler calls with the
    unresolvable-root fallback active must produce exactly ONE WARN from
    deliverable_rollup — not two.

    The autouse fixture resets _CENTRAL_ROOT_WARNED before this test (pre-call-1),
    but we do NOT reset it between call-1 and call-2.  That's the invariant under test:
    _CENTRAL_ROOT_WARNED=True set by call-1 must suppress the WARN in call-2.

    Note on concurrent-first-call window: two asyncio.to_thread threads can both read
    _CENTRAL_ROOT_WARNED=False before either sets it True, potentially causing two WARNs
    at startup. Under CPython's GIL this is benign; the once-per-process invariant is
    sequential (best-effort for the concurrent case). See _central_initiatives_dir comment.
    """
    # autouse fixture: AGENT_KLABAUTER_ROOT unset, _machine_local_get → None → fallback path.
    rollup_repo.write_plan(
        "2026-07-06-ac9-once-call1.md",
        deliverable_id="dlv-ac9-once-1",
    )
    rollup_repo.write_plan(
        "2026-07-06-ac9-once-call2.md",
        deliverable_id="dlv-ac9-once-2",
    )

    with caplog.at_level(logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"):
        # Call 1: _CENTRAL_ROOT_WARNED is False → WARN fires, sentinel set to True.
        _handler({"deliverable_id": "dlv-ac9-once-1"}, repo_root=rollup_repo.common_dir)
        # DO NOT reset _rollup_mod._CENTRAL_ROOT_WARNED here — that's the point.
        # Call 2: _CENTRAL_ROOT_WARNED is True → WARN must NOT fire again.
        _handler({"deliverable_id": "dlv-ac9-once-2"}, repo_root=rollup_repo.common_dir)

    warn_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name == "coordinator_core.ops.deliverable_rollup"
    ]
    assert len(warn_records) == 1, (
        f"Expected exactly 1 WARN from deliverable_rollup across two sequential calls "
        f"with unresolvable fallback; got {len(warn_records)}: "
        f"{[r.getMessage() for r in warn_records]}"
    )


_SKIP_CHMOD_UNRELIABLE = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 0o000 permission denial is not reliable on Windows or as root",
)


def test_unreadable_flat_scan_root_sets_internal_scan_incomplete_signal(
    rollup_repo: RollupRepo, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollup_repo.write_plan(
        "2026-07-06-unaffected.md", deliverable_id="dlv-blocked", initiative="init-unaffected"
    )

    handoffs_dir = rollup_repo.root / "state" / "handoffs"
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    (handoffs_dir / "2026-07-01-unreachable.md").write_text(
        "---\ndeliverable_id: dlv-blocked\ninitiative: init-blocked\n---\nBody.\n",
        encoding="utf-8",
    )

    original_iterdir = Path.iterdir
    resolved_handoffs_dir = handoffs_dir.resolve()

    def _fake_iterdir(self: Path):
        if self.resolve() == resolved_handoffs_dir:
            raise OSError(13, "Permission denied", str(self))
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _fake_iterdir)

    with caplog.at_level(
        logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"
    ):
        matches, scan_incomplete = _scan_artifacts_by_deliverable_id(
            rollup_repo.root, "dlv-blocked"
        )

    assert scan_incomplete is True, (
        "internal scan_incomplete signal must be True when a flat scan root "
        f"cannot be enumerated — got {scan_incomplete!r}"
    )
    assert len(matches) == 1

    dir_warnings = [
        r
        for r in caplog.records
        if str(handoffs_dir) in r.message and r.levelno == logging.WARNING
    ]
    assert dir_warnings, (
        "expected a logged WARNING naming the unreadable handoffs dir; "
        f"none found in: {[r.message for r in caplog.records]}"
    )


def test_unreadable_recursive_scan_root_sets_internal_scan_incomplete_signal(
    rollup_repo: RollupRepo, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_dir = rollup_repo.root / "archive" / "handoffs"
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "2026-07-01-unreachable.md").write_text(
        "---\ndeliverable_id: dlv-archive-blocked\ninitiative: init-x\n---\nBody.\n",
        encoding="utf-8",
    )

    original_walk = os.walk
    resolved_archive_dir = archive_dir.resolve()

    def _fake_walk(top, onerror=None, **kwargs):
        top_path = Path(top)
        if top_path.resolve() == resolved_archive_dir:
            if onerror is not None:
                onerror(OSError(13, "Permission denied", str(top_path)))
            return iter([])
        return original_walk(top, onerror=onerror, **kwargs)

    monkeypatch.setattr(_rollup_mod.os, "walk", _fake_walk)

    with caplog.at_level(
        logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"
    ):
        matches, scan_incomplete = _scan_artifacts_by_deliverable_id(
            rollup_repo.root, "dlv-archive-blocked"
        )

    assert scan_incomplete is True, (
        "internal scan_incomplete signal must be True when the recursive "
        f"archive/handoffs/ scan root cannot be enumerated — got {scan_incomplete!r}"
    )
    assert matches == []

    dir_warnings = [
        r
        for r in caplog.records
        if str(archive_dir) in r.message and r.levelno == logging.WARNING
    ]
    assert dir_warnings, (
        "expected a logged WARNING naming the unreadable archive dir; "
        f"none found in: {[r.message for r in caplog.records]}"
    )


def test_unreadable_archive_specs_scan_root_sets_internal_scan_incomplete_signal(
    rollup_repo: RollupRepo, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    specs_dir = rollup_repo.root / "archive" / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "2026-08-01-unreachable.md").write_text(
        "---\ndeliverable_id: dlv-specs-blocked\ninitiative: init-x\n---\nBody.\n",
        encoding="utf-8",
    )

    original_walk = os.walk
    resolved_specs_dir = specs_dir.resolve()

    def _fake_walk(top, onerror=None, **kwargs):
        top_path = Path(top)
        if top_path.resolve() == resolved_specs_dir:
            if onerror is not None:
                onerror(OSError(13, "Permission denied", str(top_path)))
            return iter([])
        return original_walk(top, onerror=onerror, **kwargs)

    monkeypatch.setattr(_rollup_mod.os, "walk", _fake_walk)

    with caplog.at_level(
        logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"
    ):
        matches, scan_incomplete = _scan_artifacts_by_deliverable_id(
            rollup_repo.root, "dlv-specs-blocked"
        )

    assert scan_incomplete is True, (
        "internal scan_incomplete signal must be True when the recursive "
        f"archive/specs/ scan root cannot be enumerated — got {scan_incomplete!r}"
    )
    assert matches == []

    dir_warnings = [
        r
        for r in caplog.records
        if str(specs_dir) in r.message and r.levelno == logging.WARNING
    ]
    assert dir_warnings, (
        "expected a logged WARNING naming the unreadable archive/specs dir; "
        f"none found in: {[r.message for r in caplog.records]}"
    )


def test_scan_incomplete_false_on_clean_scan(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan(
        "2026-07-06-clean.md", deliverable_id="dlv-clean", initiative="init-clean"
    )

    matches, scan_incomplete = _scan_artifacts_by_deliverable_id(rollup_repo.root, "dlv-clean")

    assert scan_incomplete is False
    assert len(matches) == 1


@_SKIP_CHMOD_UNRELIABLE
def test_handler_payload_wire_shape_includes_scan_incomplete_true(
    rollup_repo: RollupRepo, caplog
) -> None:
    handoffs_dir = rollup_repo.root / "state" / "handoffs"
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    (handoffs_dir / "2026-07-01-unreachable.md").write_text(
        "---\ndeliverable_id: dlv-wire-shape\ninitiative: init-x\n---\nBody.\n",
        encoding="utf-8",
    )

    original_mode = handoffs_dir.stat().st_mode
    os.chmod(handoffs_dir, 0o000)
    try:
        with caplog.at_level(
            logging.WARNING, logger="coordinator_core.ops.deliverable_rollup"
        ):
            result = _handler(
                {"deliverable_id": "dlv-wire-shape"}, repo_root=rollup_repo.common_dir
            )
    finally:
        os.chmod(handoffs_dir, original_mode)

    assert result["scan_incomplete"] is True, (
        "the wire payload must carry scan_incomplete=True when a scan root was "
        f"blocked — got {result.get('scan_incomplete')!r}"
    )
    _assert_schema(result, "dlv-wire-shape")

    id_warnings = [
        r
        for r in caplog.records
        if "dlv-wire-shape" in r.message and r.levelno == logging.WARNING
    ]
    assert id_warnings, (
        "expected a logged WARNING naming the affected deliverable_id; "
        f"none found in: {[r.message for r in caplog.records]}"
    )


def test_handler_payload_wire_shape_includes_scan_incomplete_false(
    rollup_repo: RollupRepo,
) -> None:
    rollup_repo.write_plan(
        "2026-07-06-clean-wire.md", deliverable_id="dlv-clean-wire", initiative="init-clean-wire"
    )
    rollup_repo.write_initiative("init-clean-wire", label="Clean Wire Initiative", status="active")

    result = _handler({"deliverable_id": "dlv-clean-wire"}, repo_root=rollup_repo.common_dir)

    assert result["scan_incomplete"] is False, (
        f"expected scan_incomplete=False for a fully-readable scan — got {result.get('scan_incomplete')!r}"
    )
    _assert_schema(result, "dlv-clean-wire")


def test_fork_equivalence_absent_entry_does_not_silently_merge(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_plan("2026-07-06-a.md", deliverable_id="dlv-alpha", initiative=None)
    rollup_repo.write_plan("2026-07-06-b.md", deliverable_id="dlv-beta", initiative=None)

    result = _handler({"deliverable_id": "dlv-alpha"}, repo_root=rollup_repo.common_dir)

    assert result["artifacts_matched"] == 1

    beta_result = _handler({"deliverable_id": "dlv-beta"}, repo_root=rollup_repo.common_dir)
    assert beta_result["artifacts_matched"] == 1


def test_scan_plan_id_match_arm(rollup_repo: RollupRepo) -> None:
    path = rollup_repo.root / "docs" / "plans" / "2026-08-13-a.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\nplan_id: pln-widget-abc123\ntitle: \"A\"\ncreated: 2026-08-13\n"
        "status: draft\ninitiative: null\n---\n\n# A\n",
        encoding="utf-8",
    )

    matches, scan_incomplete = _scan_artifacts_by_deliverable_id(
        rollup_repo.root, "pln-widget-abc123"
    )

    assert scan_incomplete is False
    assert len(matches) == 1
    assert matches[0]["plan_id"] == "pln-widget-abc123"


def test_dlv_query_artifacts_matched_invariant_under_plan_id_carrying_records(
    rollup_repo: RollupRepo,
) -> None:
    """Invariance proof for the C10b ungated ruling: a `deliverable.rollup`
    query for a `dlv-` id is UNCHANGED by the presence of `plan_id`-carrying
    records in the corpus, because the `pln-`/`dlv-` mint prefixes are
    disjoint by construction. This is the evidence leg (c)'s plan_id match
    arm is value-disjoint from every DoE-reachable input (a `dlv-` query),
    not merely an assertion."""
    rollup_repo.write_plan(
        "2026-08-13-dlv.md", deliverable_id="dlv-widget-xyz789", initiative=None
    )
    baseline = _handler(
        {"deliverable_id": "dlv-widget-xyz789"}, repo_root=rollup_repo.common_dir
    )
    assert baseline["artifacts_matched"] == 1

    plan_id_path = rollup_repo.root / "docs" / "plans" / "2026-08-13-pln.md"
    plan_id_path.write_text(
        "---\nplan_id: pln-widget-xyz789\ntitle: \"Pln\"\ncreated: 2026-08-13\n"
        "status: draft\ninitiative: null\n---\n\n# Pln\n",
        encoding="utf-8",
    )
    rollup_repo.write_handoff(
        "2026-08-13-h-pln.md", deliverable_id=None, initiative=None
    )
    handoff_path = rollup_repo.root / "state" / "handoffs" / "2026-08-13-h-pln.md"
    handoff_path.write_text(
        "---\nplan_id: pln-another-widget-def456\ntitle: \"H\"\ncreated: 2026-08-13\n"
        "branch: work/test/2026-08-13\nstatus: open\ninitiative: null\n---\n\n# H\n",
        encoding="utf-8",
    )

    after = _handler(
        {"deliverable_id": "dlv-widget-xyz789"}, repo_root=rollup_repo.common_dir
    )

    assert after["artifacts_matched"] == baseline["artifacts_matched"] == 1


def test_resolvable_root_predicate_shared_constant_shape() -> None:
    """`RESOLVABLE_ARTIFACT_ROOTS`/`SIZINGS_ONLY_ROOT` are the single source
    of truth both `deliverable_rollup._scan_artifacts_by_deliverable_id` and
    `spec_backlink_resolve.build_index` import — pins the shape so neither
    caller can silently re-fork a hard-coded root list.

    C10 leg (a) cleared (cross-repo/inbox/2026-08-13-coordinator-content-repo-em-spec-
    backlink-id-form-ruled-and-rollup-cleared.md): `SIZINGS_ONLY_ROOT` is now
    folded directly into `RESOLVABLE_ARTIFACT_ROOTS` (five entries), not a
    separate root the rollup scanner omits."""
    assert _rollup_mod.SIZINGS_ONLY_ROOT == (("state", "sizings"), "flat")
    assert _rollup_mod.RESOLVABLE_ARTIFACT_ROOTS == (
        (("docs", "plans"), "flat"),
        (("state", "handoffs"), "flat"),
        (("archive", "handoffs"), "recursive"),
        (("archive", "specs"), "recursive"),
        _rollup_mod.SIZINGS_ONLY_ROOT,
    )

    import coordinator_core.ops.spec_backlink_resolve as _resolver_mod

    assert _resolver_mod.RESOLVABLE_ARTIFACT_ROOTS is _rollup_mod.RESOLVABLE_ARTIFACT_ROOTS
    assert _resolver_mod.SIZINGS_ONLY_ROOT is _rollup_mod.SIZINGS_ONLY_ROOT


def test_ac10_resolvable_root_sets_are_equal() -> None:
    """AC10: the two callers' resolvable-root SETS are equal, with no duplicate root.

    Was `test_ac10_resolvable_root_sets_are_equal_pending_gate`, red BY
    DESIGN pending leg (a) of C10. The gate cleared
    (cross-repo/inbox/2026-08-13-coordinator-content-repo-em-spec-backlink-id-form-ruled-
    and-rollup-cleared.md): the reader (`coordinator_render_rollup.py`) is
    count-agnostic over `artifacts_matched` and agent-klabauter-resident — no DoE-side
    reader change was required. `SIZINGS_ONLY_ROOT` is now folded into
    `RESOLVABLE_ARTIFACT_ROOTS` as its own entry — both callers import the
    SAME tuple, so `SIZINGS_ONLY_ROOT` must appear in it EXACTLY once. A
    naive `frozenset(RESOLVABLE_ARTIFACT_ROOTS + (SIZINGS_ONLY_ROOT,))`
    comparison would silently dedupe a reintroduced double-add of
    `SIZINGS_ONLY_ROOT` via `frozenset` and pass either way — this assertion
    is structured to catch that instead (Review: code-reviewer P2)."""
    import coordinator_core.ops.spec_backlink_resolve as _resolver_mod

    assert _resolver_mod.RESOLVABLE_ARTIFACT_ROOTS == _rollup_mod.RESOLVABLE_ARTIFACT_ROOTS
    assert _resolver_mod.SIZINGS_ONLY_ROOT == _rollup_mod.SIZINGS_ONLY_ROOT

    # SIZINGS_ONLY_ROOT must occur exactly once in the shared tuple — a
    # duplicate (the double-scan bug) would inflate this count to 2 without
    # `frozenset` masking it away.
    assert _rollup_mod.RESOLVABLE_ARTIFACT_ROOTS.count(_rollup_mod.SIZINGS_ONLY_ROOT) == 1

    rollup_roots = frozenset(_rollup_mod.RESOLVABLE_ARTIFACT_ROOTS)
    resolver_roots = frozenset(_resolver_mod.RESOLVABLE_ARTIFACT_ROOTS)

    assert rollup_roots == resolver_roots


def test_dlv_query_resolves_via_sizing_object_only(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_sizing(
        "2026-08-13-only-a-sizing.yaml", deliverable_id="dlv-sizing-only-abc123"
    )

    result = _handler(
        {"deliverable_id": "dlv-sizing-only-abc123"}, repo_root=rollup_repo.common_dir
    )

    assert result["artifacts_matched"] == 1
    assert result["scan_incomplete"] is False


def test_scanner_finds_sizing_deliverable_id_directly(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_sizing(
        "2026-08-13-sizing-two.yaml", deliverable_id="dlv-sizing-two-def456"
    )

    matches, scan_incomplete = _scan_artifacts_by_deliverable_id(
        rollup_repo.root, "dlv-sizing-two-def456"
    )

    assert scan_incomplete is False
    assert len(matches) == 1
    assert matches[0]["deliverable_id"] == "dlv-sizing-two-def456"
    assert matches[0]["schema"] == "sizing-object"


def test_sizing_bogus_prefix_id_is_still_rejected(rollup_repo: RollupRepo) -> None:
    rollup_repo.write_sizing(
        "2026-08-13-sizing-three.yaml", deliverable_id="dlv-sizing-three-ghi789"
    )

    result = _handler(
        {"deliverable_id": "bogus-prefix-not-a-real-id"}, repo_root=rollup_repo.common_dir
    )

    assert result["artifacts_matched"] == 0


def test_read_sizing_yaml_malformed_degrades_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "malformed.yaml"
    path.write_text("deliverable_id: dlv-x\nbad: [unterminated\n", encoding="utf-8")

    result = _rollup_mod._read_sizing_yaml(path)

    assert result == {}


def test_scan_ignores_sizing_file_with_malformed_yaml(rollup_repo: RollupRepo) -> None:
    bad_path = rollup_repo.root / "state" / "sizings" / "2026-08-13-broken.yaml"
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("deliverable_id: dlv-broken\nbad: [unterminated\n", encoding="utf-8")
    rollup_repo.write_sizing(
        "2026-08-13-sizing-ok.yaml", deliverable_id="dlv-sizing-ok-jkl012"
    )

    result = _handler(
        {"deliverable_id": "dlv-sizing-ok-jkl012"}, repo_root=rollup_repo.common_dir
    )

    assert result["artifacts_matched"] == 1
    assert result["scan_incomplete"] is False
