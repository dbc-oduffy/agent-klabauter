"""upstream_behind.check merges a clean diverged land ref through dispatch.commit_merge and refuses every other divergence."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import upstream_behind
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import commit, git, give_upstream, origin_advances, world  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _identity(root: Path) -> None:
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")


def _write_commit(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text, encoding="utf-8", newline="\n")
    git(root, "add", name)
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", f"{name}: {text.strip()}")


def _origin_writes(root: Path, origin: Path, base: Path, name: str, text: str) -> None:
    other = base / f"other-{name}"
    git(base, "clone", "-q", str(origin), str(other))
    _write_commit(other, name, text)
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")


def _clean_diverged(root: Path, base: Path) -> Path:
    _identity(root)
    origin = give_upstream(root, base)
    commit(root, "mine.txt")
    origin_advances(root, origin, base, "theirs.txt")
    return origin


def _conflicting_diverged(root: Path, base: Path) -> None:
    _identity(root)
    _write_commit(root, "clash.txt", "base\n")
    origin = give_upstream(root, base)
    _write_commit(root, "clash.txt", "mine\n")
    _origin_writes(root, origin, base, "clash.txt", "theirs\n")


def test_a_clean_diverged_ref_merges_and_head_has_both_parents(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    old_head = git(root, "rev-parse", "HEAD")
    upstream = git(root, "rev-parse", "@{u}")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.MERGED and verdict.refusal is None and verdict.remedy is None
    assert git(root, "rev-parse", "HEAD^1") == old_head and git(root, "rev-parse", "HEAD^2") == upstream
    assert git(root, "rev-list", "--count", "HEAD..@{u}") == "0"
    assert (root / "mine.txt").exists() and (root / "theirs.txt").exists()
    assert "engine land-ref self-merge" in git(root, "log", "-1", "--format=%s")


def test_a_clean_diverged_ref_merges_through_the_run_id_call_too(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    assert upstream_behind.check(root, "run-x").state == upstream_behind.MERGED


def test_a_merged_ref_reads_as_clear_to_the_second_check(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    upstream_behind.check(root)
    assert upstream_behind.check(root).state == upstream_behind.AHEAD


def test_a_conflicting_diverged_ref_refuses_and_head_is_unchanged(world) -> None:
    root, base = world
    _conflicting_diverged(root, base)
    head = git(root, "rev-parse", "HEAD")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.DIVERGED and (verdict.ahead, verdict.behind) == (1, 1)
    assert "1 ahead of and 1 behind" in verdict.refusal
    assert git(root, "rev-parse", "HEAD") == head and git(root, "status", "--porcelain") == ""


def test_a_dirty_path_the_merge_touches_refuses_and_leaves_the_worktree(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    (root / "theirs.txt").write_text("foreign dirty edit\n", encoding="utf-8")
    head = git(root, "rev-parse", "HEAD")

    verdict = upstream_behind.check(root, "run-x")

    assert verdict.state == upstream_behind.DIVERGED and "theirs.txt" in verdict.remedy["collisions"]
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / "theirs.txt").read_text(encoding="utf-8") == "foreign dirty edit\n"


def test_an_unrelated_dirty_path_does_not_block_the_merge_and_survives_it(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    (root / "elsewhere.txt").write_text("dirty\n", encoding="utf-8")

    assert upstream_behind.check(root).state == upstream_behind.MERGED
    assert (root / "elsewhere.txt").read_text(encoding="utf-8") == "dirty\n"


_RECORD = "state/warp/r1/halted.json"


def _record(reason: str, at: str) -> str:
    return f'{{\n  "halted": "d",\n  "halted_at": "{at}",\n  "reason": "{reason}"\n}}\n'


def _record_diverged(root: Path, base: Path) -> None:
    _identity(root)
    (root / _RECORD).parent.mkdir(parents=True, exist_ok=True)
    _write_commit(root, _RECORD, _record("base", "2026-12-11T00:00:00+00:00"))
    origin = give_upstream(root, base)
    _write_commit(root, _RECORD, _record("mine", "2026-12-11T01:00:00+00:00"))
    other = base / "other-record"
    git(base, "clone", "-q", str(origin), str(other))
    _write_commit(other, _RECORD, _record("theirs", "2026-12-11T02:00:00+00:00"))
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")


@pytest.mark.parametrize("dirty", [False, True])
def test_a_ref_diverged_only_on_a_run_record_merges_even_when_the_record_is_dirty(world, dirty) -> None:
    root, base = world
    _record_diverged(root, base)
    if dirty:
        (root / _RECORD).write_text(_record("local dirt", "2026-12-11T03:00:00+00:00"), encoding="utf-8", newline="\n")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.MERGED, verdict
    assert git(root, "rev-parse", "HEAD^2") == git(root, "rev-parse", "@{u}")


def test_mutate_false_still_reports_diverged_and_never_merges(world) -> None:
    root, base = world
    _clean_diverged(root, base)
    head = git(root, "rev-parse", "HEAD")

    verdict = upstream_behind.check(root, mutate=False)

    assert verdict.state == upstream_behind.DIVERGED and verdict.refusal
    assert git(root, "rev-parse", "HEAD") == head


def test_a_commit_merge_refusal_keeps_the_diverged_refusal(world, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import merge_commit

    root, base = world
    _clean_diverged(root, base)
    head = git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(merge_commit, "commit_merge", lambda r, p: {"ok": False, "refused": "head-moved", "detail": None})

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.DIVERGED and "has unique local commits" in verdict.refusal
    assert git(root, "rev-parse", "HEAD") == head


def test_the_land_ref_state_reader_treats_merged_as_clear(world) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    root, base = world
    _clean_diverged(root, base)
    assert unlanded_ask._land_ref_state(root, "run-x") == "clear"
    assert git(root, "rev-parse", "HEAD^2") == git(root, "rev-parse", "@{u}")


def test_a_raising_commit_merge_keeps_the_diverged_refusal_and_names_the_error(world, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import merge_commit

    root, base = world
    _clean_diverged(root, base)
    head = git(root, "rev-parse", "HEAD")

    def boom(r, p):
        raise RuntimeError("merge-boom")

    monkeypatch.setattr(merge_commit, "commit_merge", boom)

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.DIVERGED
    assert "self-merge could not run: RuntimeError: merge-boom" in verdict.refusal
    assert git(root, "rev-parse", "HEAD") == head


def test_a_refusal_recorded_while_diverged_is_not_replayed_once_the_ref_catches_up(world) -> None:
    root, base = world
    _conflicting_diverged(root, base)
    first = upstream_behind.check(root)
    assert first.state == upstream_behind.DIVERGED and first.refusal

    git(root, "reset", "-q", "--hard", "@{u}")
    second = upstream_behind.check(root)

    assert second.state == upstream_behind.CURRENT and second.refusal is None and second.remedy is None


def test_a_gate_composed_while_diverged_bakes_no_land_ref_halt_and_the_live_fire_still_refuses(world, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate

    root, base = world
    _conflicting_diverged(root, base)
    head = git(root, "rev-parse", "HEAD")

    def handler(params, repo_root):
        verdict = upstream_behind.check(repo_root, params.get("run_id"))
        return {"arm": None, "halt": {"kind": "refusal", "reason": verdict.refusal}} if verdict.refusal else {"arm": "xs", "halt": None}

    monkeypatch.setattr(ask_gate, "_handler", handler)

    composed = ask_compose.compose_time_gate_reply(str(root), {"sizing_path": "s.md", "run_id": "run-x"})

    assert composed["halt"] is None and composed["arm"] == "xs"
    assert git(root, "rev-parse", "HEAD") == head
    live = handler({"run_id": "run-x"}, root)
    assert live["halt"] and "1 ahead of and 1 behind" in live["halt"]["reason"]

    git(root, "reset", "-q", "--hard", "@{u}")
    assert handler({"run_id": "run-x"}, root) == {"arm": "xs", "halt": None}


_PLAN = "docs/plans/p.md"


def _plan_record(reason: str, at: str) -> str:
    return (
        f'{{\n  "halted": "d",\n  "halted_at": "{at}",\n  "{HALT_PLAN_FIELD}": "{_PLAN}",\n'
        f'  "reason": "{reason}"\n}}\n'
    )


def _record_and_plan_diverged(root: Path, base: Path) -> None:
    _identity(root)
    for rel in (_RECORD, _PLAN):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
    _write_commit(root, _PLAN, "# base\n")
    _write_commit(root, _RECORD, _plan_record("base", "2026-12-11T00:00:00+00:00"))
    origin = give_upstream(root, base)
    _write_commit(root, _PLAN, "# mine\n")
    _write_commit(root, _RECORD, _plan_record("mine", "2026-12-11T01:00:00+00:00"))
    other = base / "other-plan"
    git(base, "clone", "-q", str(origin), str(other))
    _identity(other)
    _write_commit(other, _PLAN, "# theirs\n")
    _write_commit(other, _RECORD, _plan_record("theirs", "2026-12-11T02:00:00+00:00"))
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")


def test_a_dirty_plan_named_by_a_conflicted_record_does_not_block_the_merge(world) -> None:
    root, base = world
    _record_and_plan_diverged(root, base)
    (root / _PLAN).write_text("# local dirt\n", encoding="utf-8", newline="\n")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.MERGED, verdict
    assert git(root, "rev-parse", "HEAD^2") == git(root, "rev-parse", "@{u}")
    assert (root / _PLAN).read_text(encoding="utf-8") == "# theirs\n"


_DOC = "title\n\none\ntwo\nthree\nfour\nfive\nsix\n"
_ORIGIN_DOC = _DOC.replace("two", "two origin")
_LOCAL_DOC = _DOC.replace("two", "two local")


def _named_plan_diverged(root: Path, base: Path, shape: str) -> None:
    """``ours`` / ``origin``: both sides rewrite record and plan, that side newer. ``clean``: only origin changes the plan."""
    _identity(root)
    for rel in (_RECORD, _PLAN):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
    _write_commit(root, _PLAN, _DOC)
    _write_commit(root, _RECORD, _plan_record("base", "2026-12-11T00:00:00+00:00"))
    origin = give_upstream(root, base)
    other = base / "other-named"
    git(base, "clone", "-q", str(origin), str(other))
    _identity(other)
    if shape == "clean":
        _write_commit(root, "mine.txt", "mine\n")
    else:
        hours = ("02", "01") if shape == "ours" else ("01", "02")
        _write_commit(root, _PLAN, _LOCAL_DOC)
        _write_commit(root, _RECORD, _plan_record("mine", f"2026-12-11T{hours[0]}:00:00+00:00"))
        _write_commit(other, _RECORD, _plan_record("theirs", f"2026-12-11T{hours[1]}:00:00+00:00"))
    _write_commit(other, _PLAN, _ORIGIN_DOC)
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")


@pytest.mark.parametrize("shape, dirt, expected, saved", [
    ("ours", _LOCAL_DOC.replace("two", "two hand"), _LOCAL_DOC.replace("two", "two hand"), False),
    ("ours", _LOCAL_DOC.replace("six", "six hand"), _LOCAL_DOC.replace("six", "six hand"), False),
    ("origin", _LOCAL_DOC.replace("six", "six hand"), _ORIGIN_DOC.replace("six", "six hand"), False),
    ("origin", _LOCAL_DOC.replace("two", "two hand"), _ORIGIN_DOC, True),
    ("clean", _DOC.replace("six", "six hand"), _ORIGIN_DOC.replace("six", "six hand"), False),
    ("clean", _DOC.replace("two", "two hand"), _ORIGIN_DOC, True),
    ("clean", _DOC.replace("two", "two hand").replace("six", "six hand"), _ORIGIN_DOC.replace("six", "six hand"), True),
])
def test_a_dirty_halt_named_plan_merges_and_keeps_clear_hand_edits(world, monkeypatch, shape, dirt, expected, saved) -> None:
    from coordinator_core.ops.dispatch_emit import merge_commit

    root, base = world
    _named_plan_diverged(root, base, shape)
    (root / _PLAN).write_text(dirt, encoding="utf-8", newline="\n")
    replies: list = []
    real = merge_commit.commit_merge
    monkeypatch.setattr(merge_commit, "commit_merge", lambda r, p: replies.append(real(r, p)) or replies[-1])

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.MERGED, (verdict, replies)
    assert git(root, "rev-parse", "HEAD^2") == git(root, "rev-parse", "@{u}")
    assert (root / _PLAN).read_text(encoding="utf-8") == expected
    assert git(root, "diff", "--cached", "--name-only") == ""
    if saved:
        losers = [e["losing_blob"] for e in verdict.run_records_resolved if e["path"] == _PLAN]
        assert dirt.strip() in [git(root, "cat-file", "blob", sha) for sha in losers]


def test_an_unrelated_dirty_file_beside_a_named_plan_keeps_the_ref_diverged(world) -> None:
    root, base = world
    _named_plan_diverged(root, base, "clean")
    dirt = _DOC.replace("two", "two hand")
    (root / _PLAN).write_text(dirt, encoding="utf-8", newline="\n")
    (root / "mine.txt").write_text("unrelated dirt\n", encoding="utf-8", newline="\n")
    head = git(root, "rev-parse", "HEAD")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.DIVERGED, verdict
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / _PLAN).read_text(encoding="utf-8") == dirt
    assert (root / "mine.txt").read_text(encoding="utf-8") == "unrelated dirt\n"


def test_a_dirty_markdown_no_record_names_still_blocks_the_merge(world) -> None:
    root, base = world
    _record_and_plan_diverged(root, base)
    other = base / "other-plan"
    (other / "note.md").write_text("theirs\n", encoding="utf-8", newline="\n")
    git(other, "add", "note.md")
    git(other, "commit", "-q", "-m", "note")
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")
    (root / "note.md").write_text("local\n", encoding="utf-8", newline="\n")
    head = git(root, "rev-parse", "HEAD")

    verdict = upstream_behind.check(root)

    assert verdict.state == upstream_behind.DIVERGED, verdict
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / "note.md").read_text(encoding="utf-8") == "local\n"
