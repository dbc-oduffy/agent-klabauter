"""A bare wiki-path citation that does not resolve in this repo fails unless baselined.

A bare `docs/wiki/<page>.md` names this repo's wiki; a coordinator-content-repo page is cited
`coordinator-content-repo coordinator/docs/wiki/<subdir>/<page>.md`. The baseline holds the
`<file>::<page-path>` residue (non-docstring string literals, pages absent from DoE too);
it only shrinks. Test files are not read. Needs no DoE clone.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from coordinator_core.win_portability import no_console_creationflags

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REPO_ROOT = Path(__file__).resolve().parents[2]
#: A page name in a test file is a made-up fixture path, not a citation anyone follows.
_TEST_FILE = re.compile(r"(^|/)(tests/|test_[^/]*\.py$)")
_WIKI = "docs" + "/wiki/"
_CITATION = re.compile(r"(?<![\w/.\-])" + re.escape(_WIKI) + r"((?:[\w.\-]+/)*[\w.\-]+?\.md)")

BASELINE = frozenset(
    {
        "coordinator/bin/check-doctrine-citations.py::foo.md",
        "coordinator/bin/check-doctrine-citations.py::x.md",
        "coordinator/bin/coordinator-doc-new.py::lessons-outbox-schema.md",
        "coordinator/bin/coordinator-doc-new.py::spinoff-handoffs.md",
        "coordinator/bin/coordinator-doc-new.py::writing-plans.md",
        "coordinator/bin/coordinator-lesson-promote.py::coordinator/skills/pickup/SKILL.md",
        "coordinator/bin/coordinator-lesson-promote.py::foo.md",
        "coordinator/bin/coordinator-lesson-promote.py::lessons-outbox-schema.md",
        "coordinator/bin/coordinator-lesson-promote.py::some-wiki.md",
        "coordinator/bin/coordinator-queue-append.py::cross-repo-commitments-schema.md",
        "coordinator/bin/fan-out-dispatch.py::dispatching-parallel-agents.md",
        "coordinator/bin/gen-launcher-shim.py::install-surface-completeness.md",
        "coordinator/bin/lib/target_wiki_canon.py::coordinator/skills/pickup/SKILL.md",
        "coordinator/bin/lib/target_wiki_canon.py::foo.md",
        "coordinator/bin/publish.py::versioning-convention.md",
        "coordinator/bin/standup.py::machine-local-registry.md",
        "coordinator/bin/update-docs-probes.py::produce-not-prescribe.md",
        "coordinator/bin/workweek-start-goal-and-priorities.py::install-surface-completeness.md",
        "coordinator/lib/coordinator-artifact-subject.py::state-placement-law.md",
        "coordinator/scripts/setup-github-auth-1password.py::github-auth-setup.md",
        "coordinator_core/artifact_subject.py::state-placement-law.md",
        "coordinator_core/citation_graph.py::some-page.md",
        "coordinator_core/frontmatter/schema_validate.py::schema-version-gate.md",
        "coordinator_core/hooks/coordinator_reminder.py::delegate-execution.md",
        "coordinator_core/hooks/runtime_tripwire_em_check.py::coordinator-tripwires/related.md",
        "coordinator_core/install/sandbox_check.py::install-surface-completeness.md",
        "coordinator_core/ops/check_machine_local_regeneratability.py::install-surface-completeness.md",
        "coordinator_core/ops/check_machine_local_regeneratability.py::machine-local-registry.md",
        "coordinator_core/ops/check_version_consistency.py::versioning-convention.md",
        "coordinator_core/ops/coordinator_setup_state.py::coordinator-setup-state-receipt.md",
        "coordinator_core/ops/doc_content_verify.py::x.md",
        "coordinator_core/ops/edit_live_hook.py::concurrent-em-hazards.md",
        "coordinator_core/ops/emit_artifact_shape_contract.py::canonical-artifact-shapes.md",
        "coordinator_core/ops/generate_exec_summary.py::exec-summary-artifact.md",
        "coordinator_core/ops/list_reverse_drift_cmds.py::machine-local-registry.md",
        "coordinator_core/ops/validate_install_contract.py::agent-install-contract.md",
        "coordinator_core/ops/verify_coverage.py::example-retrieval-repo.md",
        "coordinator_core/ops/workweek_reverse_drift_gate.py::machine-local-registry.md",
        "coordinator_core/orientation/regenerate_cache.py::DIRECTORY_GUIDE.md",
        "coordinator_core/subagent_sandbox/provision_report.py::plan-coverage-checker.md",
        "coordinator_core/tracker_store.py::tracker-observed-set-and-concurrency.md",
        "coordinator_core/workstream_complete/directives_session_hygiene.py::install-surface-completeness.md",
        "docs/plans/2026-09-26-adopt-navigable-wiki-hierarchy.migrate.py::x.md",
    }
)


def _dangling() -> set[str]:
    listed = subprocess.run(
        ["git", "ls-files", "*.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        **no_console_creationflags(),
    ).stdout.split()
    found: set[str] = set()
    for rel in listed:
        if rel.startswith(("tasks/", "state/")) or _TEST_FILE.search(rel):
            continue
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _CITATION.finditer(text):
            if not (REPO_ROOT / _WIKI / match.group(1)).exists():
                found.add(f"{rel}::{match.group(1)}")
    return found


def test_no_new_bare_wiki_citation_that_misses_this_repo():
    new = sorted(_dangling() - BASELINE)
    assert not new, (
        "bare wiki citation resolves to nothing here; cite a DoE page as "
        "'coordinator-content-repo coordinator/docs/wiki/<subdir>/<page>.md': " + ", ".join(new)
    )


def test_baseline_has_no_stale_entries():
    stale = sorted(BASELINE - _dangling())
    assert not stale, "remove resolved entries from BASELINE: " + ", ".join(stale)
