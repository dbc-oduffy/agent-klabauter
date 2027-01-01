
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_gates as _cg
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony.commit_gates import (
    GateOutcome,
    ParsedBlocks,
    carry_gate,
    deletion_block_gate,
    has_step267_block,
    op_scope_coverage_gate,
    parse_step267_blocks,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_EM_DASH = " — "


def _git(args, cwd) -> None:
    git_setup.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, **no_console_creationflags())


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@t.example"], repo)
    _git(["config", "user.name", "t"], repo)
    return repo


def _seed_file(repo: Path, rel_path: str, content: str) -> None:
    p = repo / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _make_conflicted_repo(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "conflict.md", "base\n")
    _git(["add", "--", "conflict.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    base_branch = git_setup.run(
        ["git", "branch", "--show-current"],
        cwd=str(repo), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()

    _git(["checkout", "-q", "-b", "side"], repo)
    _seed_file(repo, "conflict.md", "side change\n")
    _git(["commit", "-q", "-am", "side change"], repo)

    _git(["checkout", "-q", base_branch], repo)
    _seed_file(repo, "conflict.md", "main change\n")
    _git(["commit", "-q", "-am", "main change"], repo)

    subprocess.run(["git", "merge", "-q", "side"], cwd=str(repo), capture_output=True, text=True, **no_console_creationflags())
    return repo


def test_parse_cli_args_normalises_backslashes_to_forward_slashes_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cg.os, "name", "nt")
    parsed = _cg._parse_cli_args(["msg.txt", "--", "a\\b\\c.md", "already/posix.md"])
    assert parsed == ("msg.txt", ["a/b/c.md", "already/posix.md"])


def test_parse_cli_args_leaves_backslashes_untouched_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cg.os, "name", "posix")
    parsed = _cg._parse_cli_args(["msg.txt", "--", "weird\\name.md"])
    assert parsed == ("msg.txt", ["weird\\name.md"])


def test_parse_blocks_deleted_and_kept() -> None:
    msg = (
        "subject\n"
        "\n"
        "Deleted (Step 2.67):\n"
        "a/one.md\n"
        "a/two.md\n"
        "\n"
        "Kept (Step 2.67):\n"
        f"a/three.md{_EM_DASH}still needed\n"
        "--- end Step 2.67 blocks ---\n"
    )
    parsed = parse_step267_blocks(msg)
    assert parsed == ParsedBlocks(
        deleted_claimed=["a/one.md", "a/two.md"],
        kept_claimed=["a/three.md"],
        kept_malformed=[],
    )
    assert has_step267_block(msg) is True


def test_parse_blocks_blank_line_inside_block_does_not_terminate() -> None:
    msg = (
        "subject\n"
        "\n"
        "Deleted (Step 2.67):\n"
        "a/one.md\n"
        "\n"
        "a/two.md\n"
        "--- end Step 2.67 blocks ---\n"
    )
    parsed = parse_step267_blocks(msg)
    assert parsed.deleted_claimed == ["a/one.md", "a/two.md"]


def test_parse_blocks_malformed_kept_line_flagged() -> None:
    msg = (
        "subject\n"
        "\n"
        "Kept (Step 2.67):\n"
        "a/no-separator.md\n"
        "--- end Step 2.67 blocks ---\n"
    )
    parsed = parse_step267_blocks(msg)
    assert parsed.kept_claimed == []
    assert parsed.kept_malformed == ["a/no-separator.md"]


def test_has_step267_block_false_on_plain_message() -> None:
    assert has_step267_block("subject\n\nprose only\n") is False


def test_deletion_gate_assertion_c_passes_well_formed_no_staged_deletions(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "tasks/my-feature/todo.md", "content")
    _git(["add", "--", "tasks/my-feature/todo.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    msg = (
        "workstream-complete: fixture-check\n"
        "\n"
        "Some prose.\n"
        "\n"
        "Kept (Step 2.67):\n"
        f"tasks/my-feature/todo.md{_EM_DASH}still load-bearing for active sibling workstream\n"
        "--- end Step 2.67 blocks ---\n"
    )

    outcome = deletion_block_gate(msg, gate_paths=["tasks/my-feature/todo.md"], cwd=repo)
    assert outcome.passed is True
    assert outcome.diagnostics == []


def test_deletion_gate_assertion_c2_fails_unstaged_deleted_claim(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "tasks/my-feature/todo.md", "content")
    _git(["add", "--", "tasks/my-feature/todo.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    msg = (
        "workstream-complete: fixture-check\n"
        "\n"
        "Deleted (Step 2.67):\n"
        "tasks/nonexistent-path.md\n"
        "\n"
        "--- end Step 2.67 blocks ---\n"
    )

    outcome = deletion_block_gate(msg, gate_paths=["tasks/nonexistent-path.md"], cwd=repo)
    assert outcome.passed is False
    assert any("NOT staged for deletion" in d for d in outcome.diagnostics)


def test_deletion_gate_assertion_1_recognizes_staged_rename_source(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    content = "content block\n" * 40
    _seed_file(repo, "week-changelog/2026-07-20.md", content)
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    old_path = repo / "week-changelog/2026-07-20.md"
    old_path.unlink()
    new_path = repo / "archive/week-changelog/2026-07-20.md"
    new_path.parent.mkdir(parents=True)
    new_path.write_text(content, encoding="utf-8")
    _git(
        [
            "add",
            "--",
            "week-changelog/2026-07-20.md",
            "archive/week-changelog/2026-07-20.md",
        ],
        repo,
    )

    name_status = subprocess.run(
        ["git", "diff", "--cached", "--name-status", "-M"],
        cwd=str(repo), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout
    assert name_status.startswith("R")

    msg = (
        "archive changelog\n"
        "\n"
        "Deleted (Step 2.67):\n"
        "week-changelog/2026-07-20.md\n"
        "--- end Step 2.67 blocks ---\n"
    )
    gate_paths = ["week-changelog/2026-07-20.md", "archive/week-changelog/2026-07-20.md"]
    outcome = deletion_block_gate(msg, gate_paths=gate_paths, cwd=repo)
    assert outcome.passed is True
    assert outcome.diagnostics == []


def test_deletion_gate_assertion_3_unrelated_rename_still_needs_no_block(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    content = "content block\n" * 40
    _seed_file(repo, "a.md", content)
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    (repo / "a.md").unlink()
    (repo / "b.md").write_text(content, encoding="utf-8")
    _git(["add", "-A"], repo)

    msg = "rename a.md to b.md\n"
    outcome = deletion_block_gate(msg, gate_paths=["a.md", "b.md"], cwd=repo)
    assert outcome.passed is True
    assert outcome.diagnostics == []


def test_deletion_gate_assertion_e_sibling_deletion_outside_scope_not_tripped(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sibling_del_file = "tasks/sibling-session/scratch.md"
    e_commit_file = "state/lessons/e-fixture.yaml"

    _seed_file(repo, sibling_del_file, "sibling scratch")
    _seed_file(repo, e_commit_file, "lesson content")
    _git(["add", "--", sibling_del_file, e_commit_file], repo)
    _git(["commit", "-q", "-m", "seed: e-fixture files"], repo)

    _git(["rm", "-q", sibling_del_file], repo)
    _seed_file(repo, e_commit_file, "updated lesson")
    _git(["add", "--", e_commit_file], repo)

    msg = "workstream-complete: e-fixture\n"

    outcome = deletion_block_gate(msg, gate_paths=[e_commit_file], cwd=repo)
    assert outcome.passed is True
    assert outcome.diagnostics == []


def test_deletion_gate_skip_when_empty_gate_paths_and_no_block(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "README.md", "x")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    outcome = deletion_block_gate("subject only\n", gate_paths=[], cwd=repo)
    assert outcome.passed is True
    assert outcome.skipped is True


def test_deletion_gate_kept_claim_missing_is_mismatch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "README.md", "x")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    msg = (
        "subject\n"
        "\n"
        "Kept (Step 2.67):\n"
        f"nowhere/ghost.md{_EM_DASH}never existed\n"
        "--- end Step 2.67 blocks ---\n"
    )
    outcome = deletion_block_gate(msg, gate_paths=["nowhere/ghost.md"], cwd=repo)
    assert outcome.passed is False
    assert any("does not exist at HEAD or in staged set" in d for d in outcome.diagnostics)


def test_deletion_gate_malformed_kept_line_is_mismatch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "README.md", "x")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)

    msg = (
        "subject\n"
        "\n"
        "Kept (Step 2.67):\n"
        "README.md\n"
        "--- end Step 2.67 blocks ---\n"
    )
    outcome = deletion_block_gate(msg, gate_paths=["README.md"], cwd=repo)
    assert outcome.passed is False
    assert any("no em-dash separator" in d for d in outcome.diagnostics)


def test_deletion_gate_f3_inverse_check_trips_on_own_unblocked_deletion(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "a/gone.md", "x")
    _git(["add", "--", "a/gone.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _git(["rm", "-q", "a/gone.md"], repo)

    outcome = deletion_block_gate("subject only\n", gate_paths=["a/gone.md"], cwd=repo)
    assert outcome.passed is False
    assert any("no Step 2.67 block" in d for d in outcome.diagnostics)


def test_deletion_gate_unmerged_index_entry_refuses_not_crashes(tmp_path: Path) -> None:
    repo = _make_conflicted_repo(tmp_path)

    msg = (
        "subject\n"
        "\n"
        "Kept (Step 2.67):\n"
        f"conflict.md{_EM_DASH}still needed\n"
        "--- end Step 2.67 blocks ---\n"
    )
    outcome = deletion_block_gate(msg, gate_paths=["conflict.md"], cwd=repo)
    assert outcome.passed is False
    assert any("staged index unreadable" in d for d in outcome.diagnostics)


def _seed_handoff(repo: Path, rel_path: str, frontmatter_body: str) -> None:
    _seed_file(
        repo,
        rel_path,
        f"---\nstatus: open\n{frontmatter_body}---\n\n# handoff\n",
    )


def test_carry_gate_skips_when_no_handoff_in_gate_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    outcome = carry_gate(repo, gate_paths=["a/one.md", "state/other/x.md"])
    assert outcome == GateOutcome(passed=True, skipped=True, diagnostics=[])


def test_carry_gate_empty_gate_paths_skips(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    outcome = carry_gate(repo, gate_paths=[])
    assert outcome == GateOutcome(passed=True, skipped=True, diagnostics=[])


def test_carry_gate_well_formed_carried_items_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-x.md",
        "carried_items:\n"
        "  - carry_id: c1\n"
        "    description: still open\n"
        "    disposition: carried\n"
        "  - carry_id: c2\n"
        "    description: done\n"
        "    disposition: closed\n"
        "    disposition_detail: closed -- superseded by c3\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-x.md"])
    assert outcome == GateOutcome(passed=True, skipped=False, diagnostics=[])


def test_carry_gate_absent_carried_items_key_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(repo, "state/handoffs/2026-08-10-y.md", "")
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-y.md"])
    assert outcome == GateOutcome(passed=True, skipped=False, diagnostics=[])


def test_carry_gate_terminal_disposition_missing_detail_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-z.md",
        "carried_items:\n"
        "  - carry_id: c1\n"
        "    description: stuck\n"
        "    disposition: blocked\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-z.md"])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("disposition_detail" in line for line in outcome.diagnostics)


def test_carry_gate_missing_carry_id_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-a.md",
        "carried_items:\n"
        "  - description: no id\n"
        "    disposition: carried\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-a.md"])
    assert outcome.passed is False
    assert any("carry_id" in line for line in outcome.diagnostics)


def test_carry_gate_unrecognized_disposition_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-b.md",
        "carried_items:\n"
        "  - carry_id: c1\n"
        "    description: weird\n"
        "    disposition: not_a_real_disposition\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-b.md"])
    assert outcome.passed is False
    assert any("not_a_real_disposition" in line for line in outcome.diagnostics)


def test_carry_gate_preserves_violation_lines_verbatim(tmp_path: Path) -> None:
    from coordinator_core.ops.handoff_carry_gate import evaluate_gate

    items = [{"description": "no id", "disposition": "carried"}]
    expected_violation = evaluate_gate(items).violations[0]

    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-c.md",
        "carried_items:\n"
        "  - description: no id\n"
        "    disposition: carried\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-c.md"])
    assert f"state/handoffs/2026-08-10-c.md: {expected_violation}" in outcome.diagnostics


def test_carry_gate_refusal_includes_restage_hint(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(
        repo,
        "state/handoffs/2026-08-10-d.md",
        "carried_items:\n"
        "  - carry_id: c1\n"
        "    disposition: blocked\n",
    )
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-d.md"])
    assert outcome.passed is False
    assert any("unstaged" in line.lower() for line in outcome.diagnostics)


def test_carry_gate_pass_has_no_restage_hint(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(repo, "state/handoffs/2026-08-10-e.md", "")
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-e.md"])
    assert outcome.diagnostics == []


def test_carry_gate_unreadable_handoff_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    handoff_as_dir = repo / "state" / "handoffs" / "2026-08-10-unreadable.md"
    handoff_as_dir.mkdir(parents=True)
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-unreadable.md"])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("could not read handoff" in line for line in outcome.diagnostics)


def test_carry_gate_staged_deletion_path_absent_from_worktree_passes(tmp_path: Path) -> None:
    """AC8: a `gate_paths` entry ABSENT from the worktree is the staged-
    deletion signal, not a generic missing-file case -- `compute_gate_paths`
    (`commit_message.py`) returns `[*commit_paths, *deleted_paths]`, so an
    EM-authored `deleted_paths` entry reaches `gate_paths` with no file
    behind it BY DESIGN (a `git rm state/handoffs/*.md`, e.g. `/distill`
    disposal). Refusing here would make deliberate handoff deletion
    impossible tree-wide -- there is nothing to carry-check about a file
    being removed, so this is a legitimate pass, never a refusal. Must key
    on the path genuinely not existing (checked BEFORE
    `read_carried_items` runs), never on catching the `OSError`
    `read_carried_items` itself would raise -- that would also swallow a
    genuinely unreadable EXISTING file (see the AC7 test above) and
    re-open AC7."""
    repo = _init_repo(tmp_path)
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-deleted.md"])
    assert outcome.passed is True
    assert outcome.diagnostics == []


def test_carry_gate_unparseable_frontmatter_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "state/handoffs/2026-08-10-f.md", "no frontmatter here\n")
    outcome = carry_gate(repo, gate_paths=["state/handoffs/2026-08-10-f.md"])
    assert outcome.passed is False
    assert any("unparseable carried_items" in line for line in outcome.diagnostics)


def test_carry_gate_scaffold_readme_is_not_a_handoff(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "state/handoffs/README.md", "# handoffs\n\nplain prose\n")
    outcome = carry_gate(repo, gate_paths=["state/handoffs/README.md"])
    assert outcome == GateOutcome(passed=True, skipped=True, diagnostics=[])
    # A real handoff with the same body still refuses.
    _seed_file(repo, "state/handoffs/2026-08-10-readme-body.md", "# handoffs\n\nplain prose\n")
    refused = carry_gate(
        repo,
        gate_paths=["state/handoffs/README.md", "state/handoffs/2026-08-10-readme-body.md"],
    )
    assert refused.passed is False
    assert not any(line.startswith("state/handoffs/README.md") for line in refused.diagnostics)


def test_fresh_repo_setup_scaffold_lands_whole_through_commit_v2(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import repo_setup
    from coordinator_core.ops.ceremony import commit_v2

    if repo_setup._plugin_root() is None:
        pytest.skip("engine-plane manifest root not resolvable; repo.setup cannot seed the scaffold")
    monkeypatch.setattr(repo_setup, "_machine_profile", lambda: "author")
    repo = _init_repo(tmp_path)
    repo_setup.handle({"root": str(repo)})
    readme = "state/handoffs/README.md"
    paths = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.split()
    assert readme in paths
    result = commit_v2._handler({"paths": paths, "message": "scaffold\n"}, repo_root=repo / ".git")
    assert result["committed"] is True, result
    landed = subprocess.run(
        ["git", "ls-tree", "-r", "HEAD", "--name-only"],
        cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.split()
    assert readme in landed


def test_carry_gate_only_filters_handoff_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_handoff(repo, "state/handoffs/2026-08-10-g.md", "")
    outcome = carry_gate(
        repo,
        gate_paths=["some/other/file.py", "state/handoffs/2026-08-10-g.md"],
    )
    assert outcome == GateOutcome(passed=True, skipped=False, diagnostics=[])


_REGISTRY_RELPATH = "coordinator_core/ops/_registry_map.py"
_OP_SCOPES_RELPATH = "coordinator_core/op_scopes.py"


def _seed_registry_map(repo: Path, op_names, *, valid: bool = True) -> None:
    p = repo / _REGISTRY_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    if valid:
        entries = "\n".join(f'    "{name}": "some.module",' for name in op_names)
        p.write_text(
            "from typing import Dict\n\n"
            f"OP_MODULE_MAP: Dict[str, str] = {{\n{entries}\n}}\n",
            encoding="utf-8",
        )
    else:
        # A dict spelled via a name that isn't OP_MODULE_MAP, so the target
        # binding is genuinely absent -- simulates a rename/restructure.
        p.write_text("SOME_OTHER_NAME = {}\n", encoding="utf-8")


def _seed_op_scopes(repo: Path, op_scope_pairs, *, valid: bool = True) -> None:
    p = repo / _OP_SCOPES_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    if valid:
        entries = "\n".join(f'    "{name}": "{scope}",' for name, scope in op_scope_pairs)
        p.write_text(
            "from typing import Dict\n\n"
            f"_OP_KEY_SCOPE: Dict[str, str] = {{\n{entries}\n}}\n",
            encoding="utf-8",
        )
    else:
        p.write_text("SOME_OTHER_NAME = {}\n", encoding="utf-8")


def test_op_scope_gate_skips_when_registry_map_not_staged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    outcome = op_scope_coverage_gate(repo, gate_paths=["some/other/file.py"])
    assert outcome == GateOutcome(passed=True, skipped=True, diagnostics=[])


def test_op_scope_gate_refuses_unclassified_op(tmp_path: Path) -> None:
    """Refuse: an op registered in OP_MODULE_MAP with no _OP_KEY_SCOPE entry."""
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["known.op", "unclassified.op"])
    _seed_op_scopes(repo, [("known.op", "none")])
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("unclassified.op" in line for line in outcome.diagnostics)
    assert not any("known.op" in line for line in outcome.diagnostics)


def test_op_scope_gate_passes_when_all_classified(tmp_path: Path) -> None:
    """Pass: every registered op has an _OP_KEY_SCOPE entry -- a scope-table
    entry with no registry counterpart (legacy/test-only) does not trip the
    gate; direction is one-way."""
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["op.a", "op.b"])
    _seed_op_scopes(
        repo,
        [("op.a", "none"), ("op.b", "common_dir"), ("legacy.only.in.scope.table", "none")],
    )
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome == GateOutcome(passed=True, skipped=False, diagnostics=[])


def test_op_scope_gate_absence_class_registry_map_deleted_skips(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome == GateOutcome(passed=True, skipped=True, diagnostics=[])


def test_op_scope_gate_absence_class_op_scopes_missing_refuses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["op.a"])
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any(_OP_SCOPES_RELPATH in line for line in outcome.diagnostics)


def test_op_scope_gate_absence_class_dict_not_found_in_registry_refuses(tmp_path: Path) -> None:
    """Absence class 3a: OP_MODULE_MAP not found by the AST walk (renamed/
    restructured) -> refuse, naming which dict was not found -- a parse
    failure must never read as 'no violations'."""
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, [], valid=False)
    _seed_op_scopes(repo, [("op.a", "none")])
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("OP_MODULE_MAP" in line for line in outcome.diagnostics)


def test_op_scope_gate_absence_class_dict_not_found_in_scopes_refuses(tmp_path: Path) -> None:
    """Absence class 3b: _OP_KEY_SCOPE not found by the AST walk -> refuse,
    naming which dict was not found."""
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["op.a"])
    _seed_op_scopes(repo, [], valid=False)
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("_OP_KEY_SCOPE" in line for line in outcome.diagnostics)


def test_op_scope_gate_refuses_on_double_module_level_rebind(tmp_path: Path) -> None:
    """P2 hardening: two module-level rebinds of OP_MODULE_MAP (e.g. a
    placeholder `= {}` followed by a later genuine `= {...}` rebind) -> the
    gate cannot know which binding is authoritative and must refuse, naming
    the variable, rather than silently reading the first one `ast.walk`
    reaches."""
    repo = _init_repo(tmp_path)
    p = repo / _REGISTRY_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "from typing import Dict\n\n"
        "OP_MODULE_MAP: Dict[str, str] = {}\n\n"
        'OP_MODULE_MAP = {"op.a": "some.module"}\n',
        encoding="utf-8",
    )
    _seed_op_scopes(repo, [("op.a", "none")])
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any("OP_MODULE_MAP" in line and "more than once" in line for line in outcome.diagnostics)


def test_op_scope_gate_same_named_local_does_not_count_as_second_binding(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    p = repo / _REGISTRY_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "from typing import Dict\n\n"
        'OP_MODULE_MAP: Dict[str, str] = {"op.a": "some.module"}\n\n'
        "def _helper():\n"
        "    OP_MODULE_MAP = {}\n"
        "    return OP_MODULE_MAP\n",
        encoding="utf-8",
    )
    _seed_op_scopes(repo, [("op.a", "none")])
    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome == GateOutcome(passed=True, skipped=False, diagnostics=[])


def test_op_scope_gate_op_scopes_present_but_unreadable_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["op.a"])
    _seed_op_scopes(repo, [("op.a", "none")])

    real_read_text = Path.read_text

    def _flaky_read_text(self, *args, **kwargs) -> str:
        if self == repo / _OP_SCOPES_RELPATH:
            raise OSError("simulated unreadable file")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_read_text)

    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any(
        _OP_SCOPES_RELPATH in line and "simulated unreadable file" in line
        for line in outcome.diagnostics
    )


def test_op_scope_gate_registry_map_present_but_unreadable_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    _seed_registry_map(repo, ["op.a"])

    real_read_text = Path.read_text

    def _flaky_read_text(self, *args, **kwargs) -> str:
        if self == repo / _REGISTRY_RELPATH:
            raise OSError("simulated unreadable file")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_read_text)

    outcome = op_scope_coverage_gate(repo, gate_paths=[_REGISTRY_RELPATH])
    assert outcome.passed is False
    assert outcome.skipped is False
    assert any(
        _REGISTRY_RELPATH in line and "simulated unreadable file" in line
        for line in outcome.diagnostics
    )


def _old_deletion_block_gate(
    msg_text: str, gate_paths, *, cwd, whole_index: bool = False
) -> GateOutcome:
    """Oracle: `deletion_block_gate` as it read BEFORE C3 -- Assertion-2's
    HEAD-membership leg was an unscoped `git ls-tree -r HEAD --name-only`
    walk over the WHOLE tree (every path, any object type), not
    `head_blobs()`'s targeted, blob-type-filtered lookup. Assertion-1 and
    Assertion-3 are UNCHANGED by C3 and are reproduced verbatim here only so
    this oracle is a complete, callable stand-in.
    """
    has_block = has_step267_block(msg_text)
    gate_scope = set(gate_paths)

    if not whole_index and not gate_paths and not has_block:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])

    parsed = parse_step267_blocks(msg_text)

    name_status_result = _cg.diff_cached_name_status(cwd, find_renames=True)
    all_staged_deletions = _cg._parse_name_status_deletions(name_status_result.stdout)
    staged_deletions = (
        [p for p in all_staged_deletions if p in gate_scope]
        if gate_scope
        else all_staged_deletions
    )
    staged_deletions_set = set(staged_deletions)

    all_rename_sources = _cg._parse_name_status_rename_sources(name_status_result.stdout)
    rename_sources = (
        [p for p in all_rename_sources if p in gate_scope] if gate_scope else all_rename_sources
    )
    staged_or_renamed_away_set = staged_deletions_set | set(rename_sources)

    staged_all_set = set()
    tracked_at_head = set()
    if parsed.kept_claimed:
        name_only_result = _cg._git(["diff", "--cached", "--name-only"], cwd=cwd)
        all_staged = [p for p in name_only_result.stdout.splitlines() if p]
        staged_all = [p for p in all_staged if p in gate_scope] if gate_scope else all_staged
        staged_all_set = set(staged_all)

        ls_tree_result = _cg._git(["ls-tree", "-r", "HEAD", "--name-only"], cwd=cwd)
        tracked_at_head = {p for p in ls_tree_result.stdout.splitlines() if p}

    diagnostics = []
    for path in parsed.deleted_claimed:
        if path not in staged_or_renamed_away_set:
            diagnostics.append(f"Deleted-claim NOT staged for deletion: {path}")

    for path in parsed.kept_claimed:
        if path not in tracked_at_head and path not in staged_all_set:
            diagnostics.append(f"Kept-claim does not exist at HEAD or in staged set: {path}")

    for raw in parsed.kept_malformed:
        diagnostics.append(
            "Kept-line has no em-dash separator (unparseable, expected "
            f"'<path> — <reason>'): {raw}"
        )

    if staged_deletions and not has_block:
        diagnostics.append("Staged deletions present but commit body has no Step 2.67 block:")
        for path in staged_deletions:
            diagnostics.append(f"  {path}")

    return GateOutcome(passed=not diagnostics, skipped=False, diagnostics=diagnostics)


def _git_stdout(args, cwd) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _shape_clean(tmp_path) -> Path:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "clean.txt", "unchanged\n")
    _git(["add", "--", "clean.txt"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    return repo


def _shape_space_path(tmp_path) -> Path:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "a dir/has space.txt", "base\n")
    _git(["add", "--", "a dir/has space.txt"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _seed_file(repo, "a dir/has space.txt", "edited\n")
    return repo


def _shape_nonascii_path(tmp_path) -> Path:
    repo = _init_repo(tmp_path)
    _seed_file(repo, "café-résumé.txt", "base\n")
    _git(["add", "--", "café-résumé.txt"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _seed_file(repo, "café-résumé.txt", "edited\n")
    return repo


def _shape_symlink(tmp_path) -> Path:
    """A symlink (mode 120000) tracked at HEAD, SYNTHESISED via a direct
    index write -- this repo runs core.symlinks=false, so a worktree
    symlink would never round-trip through git as one."""
    repo = _init_repo(tmp_path)
    _seed_file(repo, "README.md", "x")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    proc = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(repo), input="target.txt", capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    )
    blob = proc.stdout.strip()
    _git(["update-index", "--add", "--cacheinfo", f"120000,{blob},link-me"], repo)
    _git(["commit", "-q", "-m", "add symlink"], repo)
    return repo


def _shape_gitlink(tmp_path) -> Path:
    """A submodule gitlink (mode 160000) tracked at HEAD, SYNTHESISED via a
    direct index write -- this repo's own index contains no 160000 entry at
    all to build a fixture from. The pointed-to sha need not be a real
    submodule commit; git's gitlink object never resolves it locally."""
    repo = _init_repo(tmp_path)
    _seed_file(repo, "README.md", "x")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    head_sha = _git_stdout(["rev-parse", "HEAD"], repo)
    _git(["update-index", "--add", "--cacheinfo", f"160000,{head_sha},vendor/sub"], repo)
    _git(["commit", "-q", "-m", "add gitlink"], repo)
    return repo


def _kept_claim_message(path: str) -> str:
    return (
        "subject\n"
        "\n"
        "Kept (Step 2.67):\n"
        f"{path}{_EM_DASH}still needed\n"
        "--- end Step 2.67 blocks ---\n"
    )


@pytest.mark.parametrize(
    "shape,path",
    [
        pytest.param(_shape_clean, "clean.txt", id="clean_path"),
        pytest.param(_shape_space_path, "a dir/has space.txt", id="path_with_space"),
        pytest.param(_shape_nonascii_path, "café-résumé.txt", id="nonascii_path"),
        pytest.param(_shape_symlink, "link-me", id="symlink_120000"),
        pytest.param(_shape_gitlink, "vendor/sub", id="gitlink_160000"),
    ],
)
def test_deletion_gate_kept_claim_matches_pre_c3_oracle(tmp_path: Path, shape, path) -> None:
    """AC (undischarged by C3): `deletion_block_gate`'s Assertion-2
    (Kept-claim) re-pointed HEAD-membership leg (`head_blobs`) returns a
    SET-IDENTICAL answer to the pre-re-point (unscoped `git ls-tree -r HEAD
    --name-only`, no type filter) implementation.

    `head_blobs()` was patched (REGRESSION-1 fix) to admit `obj_type ==
    "commit"` (a 160000 gitlink) alongside `"blob"` -- only `"tree"` is
    excluded now -- so `gitlink_160000` matches the oracle here exactly, no
    special-case needed.

    KNOWN, REPORTED DIVERGENCE (REGRESSION-2 fix; not silently dropped --
    see the executor report): the oracle's HEAD-membership leg is an
    unscoped, UNQUOTED-nothing `git ls-tree -r HEAD --name-only` walk --
    default C-quoting applies, so a non-ASCII Kept-claimed path never
    matches the oracle's `tracked_at_head` set and the oracle wrongly
    reports it missing. `nonascii_path` is EXPECTED TO DIVERGE from the
    oracle here in ONE direction only (live.passed=True, oracle.passed=
    False) -- the live gate (`head_blobs`, unquoted `ls-tree -z`) is the
    CORRECT answer, not bug-for-bug parity with the oracle's own quoting bug.
    """
    repo = shape(tmp_path)
    msg = _kept_claim_message(path)
    live = deletion_block_gate(msg, gate_paths=[path], cwd=repo)
    oracle = _old_deletion_block_gate(msg, gate_paths=[path], cwd=repo)

    if path == "café-résumé.txt":
        assert oracle.passed is False, (
            f"oracle={oracle!r} -- expected the oracle's C-quoted ls-tree "
            "lookup to keep missing this non-ASCII path; if this now "
            "passes, the oracle's own bug may have been fixed elsewhere "
            "and this special-case should be removed"
        )
        assert live.passed is True, (
            f"live={live!r} -- expected the live (unquoted `ls-tree -z` via "
            "head_blobs) gate to correctly find this Kept-claim at HEAD"
        )
        return

    assert live.passed == oracle.passed, (
        f"live={live!r} oracle={oracle!r} -- head_blobs() vs unscoped "
        "ls-tree diverged on Kept-claim HEAD membership (see this test's "
        "own docstring)"
    )
    assert live.diagnostics == oracle.diagnostics


def test_deletion_gates_match_a_backslash_spelled_path(tmp_path: Path) -> None:
    """Both deletion gates normalize caller paths to the index's forward-slash
    keys, so a Windows-spelled path still matches its own staged deletion."""
    repo = _init_repo(tmp_path)
    _seed_file(repo, "a/gone.md", "x")
    _git(["add", "--", "a/gone.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _git(["rm", "-q", "a/gone.md"], repo)

    blocked = deletion_block_gate("subject only\n", gate_paths=["a\\gone.md"], cwd=repo)
    assert blocked.passed is False
    assert any("no Step 2.67 block" in d for d in blocked.diagnostics)

    undeclared = _cg.declared_deletion_gate(repo, ["a\\gone.md"], [])
    assert undeclared.passed is False
    declared = _cg.declared_deletion_gate(repo, ["a\\gone.md"], ["a\\gone.md"])
    assert declared.passed is True
# --- post-commit-reader gates -------------------------------------------------

_QUAD_FILES = {
    "coordinator_core/authz/classification.py": (
        "import types\nOP_CLASSIFICATION = types.MappingProxyType({\n"
        '    "a.b": 1,\n})\n'
    ),
    "coordinator_core/op_scopes.py": '_OP_KEY_SCOPE = {\n    "a.b": "none",\n}\n',
    "coordinator_core/ops/_registry_map.py": 'OP_MODULE_MAP = {\n    "a.b": "m.ab",\n}\n',
    "coordinator_core/ops/__init__.py": '_EAGER_OP_MODULES = [\n    ("m.ab", "registers"),\n]\n',
    "coordinator_core/authz/registration_quad.py": (
        "_KNOWN_UNCLASSIFIED_OPS_DEBT = frozenset()\n_KNOWN_INCOMPLETE_REGISTRATIONS = {}\n"
    ),
}


def _reader(files):
    return lambda p: files[p].encode("utf-8") if p in files else None


def test_registration_quad_gate_skips_unrelated_paths() -> None:
    outcome = _cg.registration_quad_gate("/unused", ["docs/readme.md"], _reader({}))
    assert outcome.passed and outcome.skipped


def test_registration_quad_gate_passes_complete_op() -> None:
    files = dict(_QUAD_FILES)
    files["coordinator_core/ops/ab.py"] = '@register_op("a.b")\ndef h(p):\n    pass\n'
    outcome = _cg.registration_quad_gate("/unused", ["coordinator_core/ops/ab.py"], _reader(files))
    assert outcome.passed and not outcome.skipped


def test_registration_quad_gate_refuses_op_missing_from_tables() -> None:
    files = dict(_QUAD_FILES)
    files["coordinator_core/ops/xy.py"] = '@register_op("x.y")\ndef h(p):\n    pass\n'
    outcome = _cg.registration_quad_gate("/unused", ["coordinator_core/ops/xy.py"], _reader(files))
    assert not outcome.passed
    assert "x.y" in outcome.diagnostics[0]


def test_registration_quad_gate_refuses_unparseable_surface() -> None:
    files = dict(_QUAD_FILES)
    files["coordinator_core/authz/classification.py"] = "OP_CLASSIFICATION = ({\n"
    outcome = _cg.registration_quad_gate(
        "/unused", ["coordinator_core/authz/classification.py"], _reader(files)
    )
    assert not outcome.passed


def test_claude_md_budget_gate_skips_non_markdown() -> None:
    outcome = _cg.claude_md_budget_gate("/unused", ["a.py"], _reader({}))
    assert outcome.passed and outcome.skipped


def test_claude_md_budget_gate_passes_small_governed_file(tmp_path: Path) -> None:
    (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    files = {"coordinator/CLAUDE.md": "small\n"}
    outcome = _cg.claude_md_budget_gate(tmp_path, ["coordinator/CLAUDE.md"], _reader(files))
    assert outcome.passed and not outcome.skipped


def test_claude_md_budget_gate_refuses_over_hard_limit(tmp_path: Path) -> None:
    from coordinator_core.claude_md_budget import HARD_LIMIT_BYTES

    (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    files = {"coordinator/CLAUDE.md": "x" * (HARD_LIMIT_BYTES + 1)}
    outcome = _cg.claude_md_budget_gate(tmp_path, ["coordinator/CLAUDE.md"], _reader(files))
    assert not outcome.passed
    assert "coordinator/CLAUDE.md" in outcome.diagnostics[0]


def test_machine_path_leak_gate_skips_other_files() -> None:
    outcome = _cg.machine_path_leak_gate("/unused", ["a.json"], _reader({}))
    assert outcome.passed and outcome.skipped


def test_machine_path_leak_gate_refuses_machine_path() -> None:
    files = {".claude/settings.json": '{"k": "/home/someone/x"}'}
    outcome = _cg.machine_path_leak_gate("/unused", [".claude/settings.json"], _reader(files))
    assert not outcome.passed
    assert "/home/someone/x" in outcome.diagnostics[0]


def test_machine_path_leak_gate_passes_clean_and_deleted() -> None:
    files = {".claude/settings.json": '{"k": "relative/x"}'}
    paths = [".claude/settings.json", "gone/settings.json"]
    outcome = _cg.machine_path_leak_gate("/unused", paths, _reader(files))
    assert outcome.passed and not outcome.skipped


def test_machine_path_leak_gate_fixture_exempts_only_unparseable() -> None:
    broken = {"tests/fixtures/settings.json": "{"}
    assert _cg.machine_path_leak_gate("/unused", list(broken), _reader(broken)).passed
    leaked = {"tests/fixtures/settings.json": '{"k": "/Users/me/x"}'}
    assert not _cg.machine_path_leak_gate("/unused", list(leaked), _reader(leaked)).passed


def test_op_scope_gate_refuses_when_scope_edit_is_left_out_of_paths() -> None:
    """The registry edit commits; the `_OP_KEY_SCOPE` edit is not in paths, so HEAD's scopes are judged."""
    files = {
        "coordinator_core/ops/_registry_map.py": 'OP_MODULE_MAP = {\n    "a.b": "m",\n    "x.y": "m2",\n}\n',
        "coordinator_core/op_scopes.py": '_OP_KEY_SCOPE = {\n    "a.b": "none",\n}\n',
    }
    outcome = op_scope_coverage_gate(
        "/unused", [_REGISTRY_RELPATH], read_source=_reader(files)
    )
    assert not outcome.passed
    assert "x.y" in "\n".join(outcome.diagnostics)


def test_op_scope_gate_read_source_absence_classes() -> None:
    registry = {"coordinator_core/ops/_registry_map.py": 'OP_MODULE_MAP = {\n    "a.b": "m",\n}\n'}
    refused = op_scope_coverage_gate("/unused", [_REGISTRY_RELPATH], read_source=_reader(registry))
    assert not refused.passed
    skipped = op_scope_coverage_gate("/unused", [_REGISTRY_RELPATH], read_source=_reader({}))
    assert skipped.passed and skipped.skipped
