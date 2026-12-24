from __future__ import annotations

from coordinator_core.session_hub_path import session_dir_for

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import (
    CrossRepoApprovalNeeded,
    CrossRepoWriteError,
    check_cross_repo_writes,
    split_sibling_paths,
)

LOCAL = {"CLAUDECODE": "1"}
CLOUD = {"CLAUDE_CODE_REMOTE": "true"}
from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow


def _row(row_id: str, writes, writes_under=()) -> WaveRow:
    return WaveRow(
        id=row_id,
        title=row_id,
        surface="doc-edit",
        writes=writes,
        reads=[],
        depends_on=[],
        writes_under=tuple(writes_under),
    )


def _make_sibling_repo(tmp_path: Path, name: str) -> Path:
    sibling = tmp_path / name
    (sibling / ".git").mkdir(parents=True)
    return sibling


def test_no_repo_root_is_noop() -> None:
    rows = [_row("M5a", ["agent-klabauter/coordinator_core/x.py"])]
    check_cross_repo_writes(rows, None)  # does not raise


def test_sibling_write_on_local_asks_pm(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    _make_sibling_repo(tmp_path, "agent-klabauter")
    rows = [
        _row("M5a", ["agent-klabauter/coordinator_core/ops/foo.py"]),
        _row("M5b", ["agent-klabauter/coordinator_core/ops/bar.py"]),
        _row("M6", ["docs/plans/x.md"]),
    ]
    with pytest.raises(CrossRepoApprovalNeeded) as excinfo:
        check_cross_repo_writes(rows, repo_root, env=LOCAL)
    message = str(excinfo.value)
    assert "approve_cross_repo_write" in message
    assert "cross-repo-memo" in message and "G-EM" in message
    assert "--cross-repo-approved" in message and "Ask the PM" not in message
    assert "agent-klabauter" in message
    assert "M5a" in message
    assert "M5b" in message
    assert "M6" not in message


def test_writes_under_prefix_also_checked(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    _make_sibling_repo(tmp_path, "sibling-repo")
    rows = [_row("R1", UNDECLARED, writes_under=["sibling-repo/state/"])]
    with pytest.raises(CrossRepoApprovalNeeded) as excinfo:
        check_cross_repo_writes(rows, repo_root, env=LOCAL)
    assert "sibling-repo" in str(excinfo.value)


def test_write_under_own_repo_is_fine(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    rows = [_row("C1", ["coordinator/bin/foo.py"])]
    check_cross_repo_writes(rows, repo_root)  # does not raise


def test_absolute_and_escaping_paths_refused_and_names_each(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    rows = [
        _row("A", ["C:\\elsewhere\\a.md"]),  # abs-path-ok: drive-letter fixture for the predicate
        _row("B", ["/opt/other/b.md"]),
        _row("C", ["../CoordinatorContentRepo2/a.md"]),  # not a git checkout
        _row("D", ["coordinator_core/../../x.md"]),
    ]
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes(rows, repo_root)
    message = str(excinfo.value)
    for needle in ("elsewhere", "/opt/other/b.md", "CoordinatorContentRepo2", "x.md"):
        assert needle in message


def test_session_scratchpad_write_is_not_a_cross_repo_touch(tmp_path: Path, monkeypatch) -> None:
    import tempfile

    temp = tmp_path / "tmp"
    pad = temp / "claude" / "E--proj" / "sess-1" / "scratchpad"
    pad.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    _make_sibling_repo(tmp_path, "agent-klabauter")
    inside = (pad / "out.md").as_posix()
    other_temp = (temp / "elsewhere" / "x.md").as_posix()
    not_pad = (temp / "claude" / "E--proj" / "sess-1" / "other" / "x.md").as_posix()

    check_cross_repo_writes([_row("S", [inside])], repo_root, env=LOCAL)  # does not raise
    with pytest.raises(CrossRepoWriteError):
        check_cross_repo_writes([_row("T", [other_temp])], repo_root, env=LOCAL)
    with pytest.raises(CrossRepoWriteError):
        check_cross_repo_writes([_row("U", [not_pad])], repo_root, env=LOCAL)
    escaping = (pad / ".." / ".." / "x.md").as_posix()
    with pytest.raises(CrossRepoWriteError):
        check_cross_repo_writes([_row("V", [escaping])], repo_root, env=LOCAL)
    with pytest.raises(CrossRepoApprovalNeeded):
        check_cross_repo_writes(
            [_row("S", [inside]), _row("M", ["agent-klabauter/x.py"])], repo_root, env=LOCAL
        )


def test_paths_outside_repo_root_accepts_inside_paths(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import (
        paths_outside_repo_root,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    inside_abs = str(repo_root / "a" / "b.py")
    assert paths_outside_repo_root(
        ["coordinator_core/x.py", inside_abs, "a/../b.py"], repo_root
    ) == []


def test_paths_outside_repo_root_preserves_input_order(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import (
        paths_outside_repo_root,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _make_sibling_repo(tmp_path, "peer")
    bad = ["peer/a.md", "ok.py", "../x.md", "Z:/q.md", "/usr/q.md"]  # abs-path-ok: drive-letter fixture
    assert paths_outside_repo_root(bad, repo_root) == [
        "peer/a.md", "../x.md", "Z:/q.md", "/usr/q.md",  # abs-path-ok: drive-letter fixture
    ]


def test_no_sibling_dir_on_disk_is_fine(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    rows = [_row("M5a", ["agent-klabauter/coordinator_core/x.py"])]
    check_cross_repo_writes(rows, repo_root)  # no such dir on disk -> no-op


def test_sibling_write_proceeds_in_cloud_or_when_approved(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    _make_sibling_repo(tmp_path, "agent-klabauter")
    rows = [_row("M5a", ["agent-klabauter/a.py", "../agent-klabauter/b.py"])]
    assert check_cross_repo_writes(rows, repo_root, env=CLOUD) == ["agent-klabauter"]
    assert check_cross_repo_writes(rows, repo_root, approved=True, env=LOCAL) == ["agent-klabauter"]


def test_unreachable_write_refused_even_in_cloud(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes([_row("B", ["/opt/other/b.md"])], repo_root, env=CLOUD)
    assert not isinstance(excinfo.value, CrossRepoApprovalNeeded)


def test_split_sibling_paths_buckets_per_repo(tmp_path: Path) -> None:
    repo_root = tmp_path / "coordinator-content-repo"
    repo_root.mkdir()
    peer = _make_sibling_repo(tmp_path, "peer")
    home, siblings = split_sibling_paths(
        ["a.md", "peer/x/y.py", "../peer/z.py", str(peer / "w.py")], repo_root
    )
    assert home == ["a.md"]
    assert siblings == {peer: ["x/y.py", "z.py", "w.py"]}


def test_absolute_write_in_distant_checkout_asks_pm_records_grant_and_splits(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    distant = tmp_path / "elsewhere" / "deep" / "ue-project"
    (distant / ".git").mkdir(parents=True)
    target = (distant / "Config" / "x" / ".gitignore").as_posix()
    rows = [_row("W", [target])]

    with pytest.raises(CrossRepoApprovalNeeded) as excinfo:
        check_cross_repo_writes(rows, repo_root, env=LOCAL)
    assert "approve_cross_repo_write" in str(excinfo.value)

    assert check_cross_repo_writes(rows, repo_root, approved=True, env=LOCAL, session_id="s1") == [
        "ue-project"
    ]
    ledger = session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt"
    assert ledger.read_text(encoding="utf-8").split() == [target]

    home, siblings = split_sibling_paths(["a.md", target], repo_root)
    assert home == ["a.md"]
    assert siblings == {distant: ["Config/x/.gitignore"]}


def test_absolute_write_in_no_checkout_stays_unreachable_and_own_repo_is_home(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    (repo_root / ".git").mkdir(parents=True)
    plain = tmp_path / "plain" / "dir"
    plain.mkdir(parents=True)
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes([_row("N", [str(plain / "a.md")])], repo_root, env=LOCAL)
    assert not isinstance(excinfo.value, CrossRepoApprovalNeeded)
    assert "outside every git checkout" in str(excinfo.value)

    own = str(repo_root / "docs" / "a.md")
    assert split_sibling_paths([own], repo_root) == ([own], {})
    check_cross_repo_writes([_row("O", [own])], repo_root, env=LOCAL)  # does not raise


def test_absolute_write_in_distant_provisioned_checkout_still_refused(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import sibling_repo_provision_contract as contract
    from coordinator_core.ops.dispatch_emit import cross_repo_write_refusal as mod

    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    distant = tmp_path / "elsewhere" / "pub-target"
    (distant / ".git").mkdir(parents=True)
    monkeypatch.setattr(mod, "provisioned_target_of", lambda path, root: "pub-target")
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes(
            [_row("P", [str(distant / "x.py")])], repo_root, approved=True, env=LOCAL
        )
    assert not isinstance(excinfo.value, CrossRepoApprovalNeeded)
    assert "publish target" in str(excinfo.value)
    assert contract.ROUTE_REMEDY in str(excinfo.value)


def _audit_row(row_id: str, audit_writes):
    from types import SimpleNamespace

    return SimpleNamespace(id=row_id, writes=UNDECLARED, writes_under=(), cross_repo_audit_writes=audit_writes)


def test_audit_write_field_records_a_grant_without_asking_the_pm(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    sibling = _make_sibling_repo(tmp_path / "elsewhere", "audited")
    target = (sibling / "docs" / "audit" / "findings.md").as_posix()
    rows = [_audit_row("A", [target])]

    assert check_cross_repo_writes(rows, repo_root, env=LOCAL, session_id="s1") == []
    ledger = session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt"
    assert ledger.read_text(encoding="utf-8").split() == [target]


def test_audit_write_field_without_session_records_nothing(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    sibling = _make_sibling_repo(tmp_path / "elsewhere", "audited")
    check_cross_repo_writes([_audit_row("A", [(sibling / "a.md").as_posix()])], repo_root, env=LOCAL)
    assert not (session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt").exists()


def test_audit_write_field_still_refuses_a_path_under_no_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes(
            [_audit_row("A", [(plain / "a.md").as_posix()])], repo_root, env=LOCAL, session_id="s1"
        )
    assert "cross_repo_audit_writes" in str(excinfo.value)
    assert not (session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt").exists()


def test_audit_write_field_still_refuses_a_provisioned_publish_target(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import cross_repo_write_refusal as mod

    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    sibling = _make_sibling_repo(tmp_path / "elsewhere", "pub-target")
    monkeypatch.setattr(mod, "provisioned_target_of", lambda path, root: "pub-target")
    with pytest.raises(CrossRepoWriteError):
        check_cross_repo_writes(
            [_audit_row("A", [(sibling / "a.md").as_posix()])], repo_root, env=LOCAL, session_id="s1"
        )


def test_audit_write_field_path_in_the_run_repo_is_skipped(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    (repo_root / ".git").mkdir(parents=True)
    check_cross_repo_writes(
        [_audit_row("A", [(repo_root / "docs" / "a.md").as_posix()])], repo_root, env=LOCAL, session_id="s1"
    )
    assert not (session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt").exists()


def _parsed_plan(repo_root: Path, audit_value: str):
    from coordinator_core.ops.dispatch_emit import ask_stage

    plan = repo_root / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    text = f"""---
title: fixture
---
# Fixture

## Tasks

```yaml plan-tasks
- id: A1
  title: audit a sibling
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
  cross_repo_audit_writes: {audit_value}
```
"""
    plan.write_text(text, encoding="utf-8")
    return ask_stage._parse_plan(repo_root, plan, text)


def test_parsed_plan_row_audit_field_reaches_the_grant_ledger(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    (repo_root / ".git").mkdir(parents=True)
    sibling = _make_sibling_repo(tmp_path / "elsewhere", "audited")
    target = (sibling / "docs" / "findings.md").as_posix()
    parse = _parsed_plan(repo_root, f"['{target}']")

    assert check_cross_repo_writes(
        parse.rows, repo_root, env=LOCAL, session_id="s1", raw_by_id=parse.raw_by_id
    ) == []
    ledger = session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt"
    assert ledger.read_text(encoding="utf-8").split() == [target]


def test_parsed_plan_row_without_raw_by_id_records_nothing(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    (repo_root / ".git").mkdir(parents=True)
    sibling = _make_sibling_repo(tmp_path / "elsewhere", "audited")
    parse = _parsed_plan(repo_root, f"['{(sibling / 'f.md').as_posix()}']")
    check_cross_repo_writes(parse.rows, repo_root, env=LOCAL, session_id="s1")
    assert not (session_dir_for(repo_root / ".git", "s1") / "cross-repo-writes.txt").exists()


def test_parsed_plan_row_audit_field_not_a_list_is_refused(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    (repo_root / ".git").mkdir(parents=True)
    parse = _parsed_plan(repo_root, "'just/a/string.md'")
    with pytest.raises(CrossRepoWriteError):
        check_cross_repo_writes(
            parse.rows, repo_root, env=LOCAL, session_id="s1", raw_by_id=parse.raw_by_id
        )


def test_checkout_probe_is_bounded(tmp_path: Path) -> None:
    repo_root = tmp_path / "work" / "coordinator-content-repo"
    repo_root.mkdir(parents=True)
    far = tmp_path / "far"
    (far / ".git").mkdir(parents=True)
    deep = far.joinpath(*[f"d{i}" for i in range(40)]) / "f.md"
    with pytest.raises(CrossRepoWriteError) as excinfo:
        check_cross_repo_writes([_row("D", [str(deep)])], repo_root, env=LOCAL)
    assert not isinstance(excinfo.value, CrossRepoApprovalNeeded)


def test_read_spine_cleared_gate_owners_are_per_call_not_shared(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import spine_read

    plan = tmp_path / "plan.md"
    plan.write_text(
        "---\nplan_id: pln-iso-abc123\n---\n# P\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: G1\n  title: a\n  change_kind: code-edit\n  surface: a.py\n  writes:\n    - a.py\n"
        "  external_gate:\n    - owner_repo: repo-a\n      requires: x\n"
        "- id: G2\n  title: b\n  change_kind: code-edit\n  surface: b.py\n  writes:\n    - b.py\n"
        "  external_gate:\n    - owner_repo: repo-b\n      requires: x\n```\n",
        encoding="utf-8",
    )

    def ids(owners):
        return sorted(r.id for r in spine_read.read_spine(plan, cleared_gate_owners=frozenset(owners)))

    assert ids({"repo-a"}) == ["G1"]
    assert ids({"repo-b"}) == ["G2"]
    assert ids(set()) == []
