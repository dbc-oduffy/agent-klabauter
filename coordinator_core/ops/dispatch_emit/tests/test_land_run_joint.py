"""land_run joint mode: one commit over a co-tenant cycle's union, one test leg, a Joint-Land trailer per run."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_run_landed, halted_withheld_index
from coordinator_core.ops.dispatch_emit import joint_leg_verdict as jlv
from coordinator_core.ops.dispatch_emit import land_run_joint as joint
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

_REAL_LAUNCH = jlv.launch

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

A = "ask-20261121T100000-aaaaaa"
B = "ask-20261121T101000-bbbbbb"
SHARED = "bin/shared.py"
BASE = "".join(f"line{i}\n" for i in range(1, 9))


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = git_setup.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, input=stdin, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8")


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8")).strip()


def _edit(text: str, line: int, to: str) -> str:
    rows = text.splitlines(keepends=True)
    rows[line - 1] = to + "\n"
    return "".join(rows)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@t")
    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "bin").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    (root / SHARED).write_text(BASE, encoding="utf-8", newline="\n")
    (root / "a.py").write_text("a0\n", encoding="utf-8", newline="\n")
    (root / "b.py").write_text("b0\n", encoding="utf-8", newline="\n")
    (root / "bin/tests").mkdir()
    (root / "bin/tests/test_shared.py").write_text("def test_ok():\n    pass\n", encoding="utf-8", newline="\n")
    _git(root, "add", "--", SHARED, "a.py", "b.py", "bin/tests/test_shared.py")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _halt(
    root: Path, run_id: str, own: dict, own_shared: str, kept_shared: str | None = None, record: str = "delta",
    baseline_shared: str = BASE,
) -> None:
    """A halted co_tenant_wait run withholding SHARED plus its own file, with its own-delta image of SHARED.

    `record` names where the run keeps SHARED: "delta" (own-delta plus baseline), "print" (a withheld-prints blob,
    no own-delta, no baseline), "typed" (a ``{kind: co_tenant}`` print), "none" (nowhere)."""
    rd = root / "state/warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    head = _git(root, "rev-parse", "HEAD").strip()
    halted_run.write_halt_marker(rd, halted="co_tenant_wait", sizing_rel=None, run_base_sha=head)
    withheld = [SHARED, *own]
    halted_run.record_withheld(rd, {p: "hunks" for p in withheld})
    kept = {SHARED: _blob(root, kept_shared or own_shared), **{p: _blob(root, t) for p, t in own.items()}}
    (rd / "kept.json").write_text(json.dumps({"chunks": {"X1": {"paths": kept}}, "plan_gate": None}), encoding="utf-8")
    baseline = {p: _blob(root, _git(root, "show", f"HEAD:{p}")) for p in own}
    if record == "delta":
        baseline[SHARED] = _blob(root, baseline_shared)
    (rd / "manifest.json").write_text(json.dumps({"write_baseline": baseline}), encoding="utf-8")
    deltas = {p: {"blob": _blob(root, t)} for p, t in own.items()}
    if record == "delta":
        deltas[SHARED] = {"blob": _blob(root, own_shared)}
    (rd / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": deltas}), encoding="utf-8")
    prints = {p: _blob(root, t) for p, t in own.items()}
    if record == "print":
        prints[SHARED] = _blob(root, own_shared)
    elif record == "typed":
        prints[SHARED] = {"kind": "co_tenant", "owner": "ask-20261121T109999-ffffff"}
    (rd / "withheld-prints.json").write_text(json.dumps(prints), encoding="utf-8")
    halted_withheld_index.add_run(root, run_id, withheld)


def _pair(
    root: Path, a_text: str, b_text: str, worktree: str, kept_a: str | None = None, kept_b: str | None = None,
    record_a: str = "delta", record_b: str = "delta",
) -> None:
    _halt(root, A, {"a.py": "a1\n"}, a_text, kept_a, record_a)
    _halt(root, B, {"b.py": "b1\n"}, b_text, kept_b, record_b)
    (root / SHARED).write_text(worktree, encoding="utf-8", newline="\n")
    (root / "a.py").write_text("a1\n", encoding="utf-8", newline="\n")
    (root / "b.py").write_text("b1\n", encoding="utf-8", newline="\n")


@pytest.fixture
def leg(monkeypatch):
    calls: list = []

    real_key = jlv.leg_key

    def keyed(head_sha, ids, union, composed, root, seeds):
        key = real_key(head_sha, ids, union, composed, root, seeds)
        calls.append(("+".join(sorted(ids)), list(union), list(seeds)))
        if record[0]:
            jlv._write_record(root, ids, {"key": key, "verdict": calls_verdict[0], "detail": "detail"})
        return key

    def never_in_op(*args, **kwargs):
        raise AssertionError("land ran the test leg inside the op")

    calls_verdict = ["green"]
    record = [True]
    spawns: list = []
    monkeypatch.setattr(jlv, "leg_key", keyed)
    monkeypatch.setattr(joint, "run_leg", never_in_op)
    monkeypatch.setattr(jlv, "launch", lambda root, ids, key, spawn=None: spawns.append((list(ids), key)) or True)
    keyed.calls, keyed.verdict, keyed.record, keyed.spawns = calls, calls_verdict, record, spawns
    return keyed


def _land(root: Path, ids: list) -> dict:
    return joint.land_now(root, root, {"joint": ids})


def test_cycle_lands_as_one_commit_with_a_trailer_per_run_and_composes_the_shared_path(repo, leg):
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    both = _edit(a_text, 8, "B-EIGHT")
    _pair(repo, a_text, b_text, both)
    reply = _land(repo, [B, A])
    assert reply["committed"] is True and not reply["partial"], reply
    assert {r["run_id"] for r in reply["landed"]} == {A, B}
    assert _git(repo, "log", "--format=%H", f"--grep=Joint-Land: {A}").split() == [reply["sha"]]
    sha = reply["sha"]
    message = _git(repo, "log", "-1", "--format=%B", sha)
    assert f"Joint-Land: {A}" in message and f"Joint-Land: {B}" in message
    assert _git(repo, "show", f"{sha}:{SHARED}").replace("\r\n", "\n") == both
    assert _git(repo, "show", f"{sha}:a.py").strip() == "a1" and _git(repo, "show", f"{sha}:b.py").strip() == "b1"
    assert len(leg.calls) == 1 and leg.calls[0][0] == f"{A}+{B}"
    assert {SHARED, "a.py", "b.py"} <= set(leg.calls[0][1]) and leg.calls[0][2] == ["bin/tests/test_shared.py"]
    assert halted_run._read(ask_contract.record_dir(repo, A))["status"] == "landed"
    assert halted_run._read(ask_contract.record_dir(repo, B))["status"] == "landed"


def test_composed_blob_is_head_plus_own_deltas_never_a_foreign_worktree_hunk(repo, leg):
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    foreign = _edit(_edit(_edit(BASE, 1, "A-ONE"), 8, "B-EIGHT"), 4, "FOREIGN")
    _pair(repo, a_text, b_text, foreign, kept_a=foreign, kept_b=foreign)
    reply = _land(repo, [A, B])
    assert reply["committed"] is True, reply
    committed = _git(repo, "show", f"HEAD:{SHARED}").replace("\r\n", "\n")
    assert "FOREIGN" not in committed and "A-ONE" in committed and "B-EIGHT" in committed
    assert SHARED in reply["composed"]


def test_overlapping_hunk_refuses_typed_before_any_export_or_commit(repo, leg):
    a_text, b_text = _edit(BASE, 3, "A-THREE"), _edit(BASE, 3, "B-THREE")
    _pair(repo, a_text, b_text, a_text)
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [A, B])
    assert reply["committed"] is False and reply["refused"] == joint.REFUSED_OVERLAP
    assert SHARED in reply["error"] and B in reply["error"] and A in reply["error"]
    assert leg.calls == [] and _git(repo, "rev-parse", "HEAD").strip() == head
    assert _git(repo, "diff", "--cached", "--name-only").strip() == ""


def test_runs_that_are_not_a_cycle_are_refused_typed(repo, leg):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), BASE)
    (repo / "state/warp" / B / "halted.json").unlink()
    halted_withheld_index.remove_run(repo, B)
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_NOT_CYCLE and reply["committed"] is False
    assert leg.calls == []


def test_three_runs_sharing_one_path_confirm_as_one_cycle(repo, leg):
    c = "ask-20261121T102000-cccccc"
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), BASE)
    _halt(repo, c, {"a.py": "a1\n"}, _edit(BASE, 5, "C"))
    assert joint.confirm_cycle(repo, [A, B, c]) is True
    assert joint.confirm_cycle(repo, [A, B, c, "ask-20261121T103000-dddddd"]) is False


@pytest.mark.parametrize("ids", [None, "x", [], [A], [A, A], [A, "../escape"]])
def test_malformed_ids_are_refused_typed(repo, leg, ids):
    reply = joint.land_now(repo, repo, {"joint": ids})
    assert reply["refused"] == joint.REFUSED_IDS and reply["committed"] is False


def test_red_leg_refuses_and_commits_nothing(repo, leg):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    leg.verdict[0] = "red"
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_LEG_RED and reply["committed"] is False
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert _git(repo, "diff", "--cached", "--name-only").strip() == ""


def _plain_pair(repo: Path) -> None:
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))


def test_no_record_replies_awaiting_spawns_once_and_never_runs_the_leg_in_the_op(repo, leg):
    _plain_pair(repo)
    leg.record[0] = False
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [B, A])
    assert reply["committed"] is False and reply["awaiting"] == "joint-test-leg" and reply["joint"] == [A, B]
    assert reply["key"] == leg.spawns[0][1] and len(leg.spawns) == 1 and leg.spawns[0][0] == [A, B]
    assert A in reply["remedy"] and "dispatch.land_run" in reply["remedy"]
    assert _git(repo, "rev-parse", "HEAD").strip() == head


def test_a_record_taken_before_head_moved_is_stale_and_awaits_again(repo, leg):
    _plain_pair(repo)
    leg.record[0] = False
    first = _land(repo, [A, B])
    assert first["awaiting"] == "joint-test-leg"
    jlv._write_record(repo, [A, B], {"key": first["key"], "verdict": "green", "detail": "d"})
    _advance(repo, "unrelated.py", "x\n")
    second = _land(repo, [A, B])
    assert second["awaiting"] == "joint-test-leg" and second["key"] != first["key"] and second["committed"] is False


def test_a_live_leg_marker_awaits_with_zero_spawns(repo, leg, monkeypatch):
    _plain_pair(repo)
    leg.record[0] = False
    monkeypatch.setattr(jlv, "launch", _REAL_LAUNCH)
    spawned: list = []
    monkeypatch.setattr(
        "coordinator_core.ops.ceremony.detached_spawn.spawn_detached", lambda *a, **k: spawned.append(a) or True,
    )
    assert jlv.claim_inflight(repo, [A, B], "older-key")
    reply = _land(repo, [A, B])
    assert reply["awaiting"] == "joint-test-leg" and spawned == []


def test_a_red_record_refuses_and_commits_nothing_without_launching(repo, leg):
    _plain_pair(repo)
    leg.verdict[0] = "red"
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_LEG_RED and leg.spawns == []


def test_a_launch_that_fails_refuses_inconclusive_and_never_awaits(repo, leg, monkeypatch):
    _plain_pair(repo)
    leg.record[0] = False
    monkeypatch.setattr(jlv, "launch", lambda root, ids, key, spawn=None: False)
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_LEG_INCONCLUSIVE and "awaiting" not in reply and reply["committed"] is False


def test_an_inconclusive_record_is_cleared_and_refuses(repo, leg):
    _plain_pair(repo)
    leg.verdict[0] = "inconclusive"
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_LEG_INCONCLUSIVE and reply["committed"] is False
    assert not jlv.record_path(repo, [A, B]).exists()


def test_a_committed_reply_carries_the_leg_key(repo, leg):
    _plain_pair(repo)
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and isinstance(reply["leg_key"], str) and reply["leg_key"]


def test_pre_existing_leg_lands_with_an_advisory(repo, leg):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    leg.verdict[0] = "pre_existing"
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and reply["advisory"]


def test_a_run_left_partial_fails_the_landing(repo, leg, monkeypatch):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    from coordinator_core.ops.dispatch_emit import combined_landing

    monkeypatch.setattr(combined_landing, "_unkept_at_head", lambda root, run_id, *_: ["x.py"] if run_id == B else [])
    monkeypatch.setattr(combined_landing, "_classify", lambda root, run_id, declared, *_: (None, ["x.py"] if run_id == B else []))
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and [p["run_id"] for p in reply["partial"]] == [B]
    assert "partial" in reply["error"] and reply["incomplete_reasons"]


def _commit_files(repo: Path, sha: str) -> set:
    names = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
    return {n for n in names if not n.startswith("state/warp/")}


def test_peer_entries_stay_staged_and_out_of_the_commit_while_own_bytes_land(repo, leg):
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    both = _edit(a_text, 8, "B-EIGHT")
    _pair(repo, a_text, b_text, both)
    (repo / "peer.py").write_text("p\n", encoding="utf-8")
    peer_shared = _edit(both, 4, "PEER-STAGED")
    (repo / SHARED).write_text(peer_shared, encoding="utf-8", newline="\n")
    _git(repo, "add", "--", "peer.py", SHARED)
    peer_blob = _git(repo, "rev-parse", f":{SHARED}").strip()
    (repo / SHARED).write_text(_edit(both, 5, "PEER-WORKTREE"), encoding="utf-8", newline="\n")
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and not reply["partial"], reply
    sha = reply["sha"]
    assert _commit_files(repo, sha) == {SHARED, "a.py", "b.py"}
    assert _git(repo, "show", f"{sha}:{SHARED}").replace("\r\n", "\n") == both
    assert _git(repo, "ls-tree", sha, "peer.py").strip() == ""
    assert _git(repo, "rev-parse", f":{SHARED}").strip() == peer_blob
    assert sorted(_git(repo, "diff", "--cached", "--name-only").split()) == [SHARED, "peer.py"]
    assert _git(repo, "diff", "--cached", "--name-only", "--", "a.py", "b.py").strip() == ""
    assert (repo / SHARED).read_text(encoding="utf-8").count("PEER-WORKTREE") == 1


def test_joint_land_recognises_halted_runs_that_share_a_withheld_path_without_a_live_holder(repo, leg):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    assert joint.confirm_cycle(repo, [A, B]) is True


def test_a_withheld_path_with_no_own_blob_refuses_and_never_reads_the_worktree(repo, leg):
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"), record_b="none")
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_COMPOSE and reply["committed"] is False
    assert SHARED in reply["error"] and B in reply["error"]
    assert leg.calls == [] and _git(repo, "rev-parse", "HEAD").strip() == head


def test_a_withheld_print_blob_is_never_an_own_blob_even_when_it_carries_a_peers_hunks(repo, leg):
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    foreign = _edit(_edit(a_text, 8, "B-EIGHT"), 4, "FOREIGN")
    _pair(repo, a_text, b_text, foreign, kept_a=foreign, record_a="print", record_b="print")
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [A, B])
    assert reply["refused"] == joint.REFUSED_COMPOSE and reply["committed"] is False
    assert SHARED in reply["error"] and "no own blob" in reply["error"]
    assert leg.calls == [] and _git(repo, "rev-parse", "HEAD").strip() == head


def test_an_own_delta_over_the_merge_cap_is_named_too_large_not_an_overlap(repo, leg, monkeypatch):
    from coordinator_core.git import own_delta_merge

    _pair(repo, _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT"), _edit(_edit(BASE, 1, "A-ONE"), 8, "B-EIGHT"))
    _advance(repo, SHARED, _edit(BASE, 4, "HEAD-FOUR"), keep_worktree=True)
    monkeypatch.setattr(own_delta_merge, "MAX_FOLD_LINES", 3)
    reply = _land(repo, [A, B])
    assert reply["committed"] is False and reply["refused"] == joint.REFUSED_TOO_LARGE, reply
    assert "too large to merge" in reply["error"] and "MAX_FOLD_LINES=3" in reply["error"]
    assert "overlaps" not in reply["error"]


def _dirty_baseline_pair(repo: Path) -> str:
    dirty = _edit(BASE, 4, "PEER")
    a_text = _edit(_edit(dirty, 4, "PEER+A"), 1, "A-ONE")
    _halt(repo, A, {"a.py": "a1\n"}, a_text, baseline_shared=dirty)
    _halt(repo, B, {"b.py": "b1\n"}, _edit(BASE, 8, "B-EIGHT"))
    (repo / SHARED).write_text(a_text, encoding="utf-8", newline="\n")
    (repo / "a.py").write_text("a1\n", encoding="utf-8", newline="\n")
    (repo / "b.py").write_text("b1\n", encoding="utf-8", newline="\n")
    return a_text


def _advance(repo: Path, rel: str, text: str, keep_worktree: bool = False) -> None:
    """Commit `text` as `rel` at HEAD; `keep_worktree` puts the file's prior worktree bytes back, as a peer's
    commit leaves the run's own uncommitted image in place."""
    prior = (repo / rel).read_bytes() if keep_worktree else None
    (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", f"advance {rel}", "--", rel)
    if prior is not None:
        (repo / rel).write_bytes(prior)


def test_a_path_unchanged_since_the_run_base_never_reports_overlap_over_a_dirty_baseline(repo, leg):
    a_text = _dirty_baseline_pair(repo)
    (repo / "c.py").write_text("c0\n", encoding="utf-8", newline="\n")
    _advance(repo, "c.py", "c0\n")
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and reply.get("refused") is None, reply
    committed = _git(repo, "show", f"HEAD:{SHARED}").replace("\r\n", "\n")
    assert committed == _edit(a_text, 8, "B-EIGHT")


def test_a_path_advanced_at_head_over_the_run_hunk_still_refuses_overlap(repo, leg):
    _dirty_baseline_pair(repo)
    _advance(repo, SHARED, _edit(BASE, 4, "HEAD-FOUR"), keep_worktree=True)
    head = _git(repo, "rev-parse", "HEAD").strip()
    reply = _land(repo, [A, B])
    assert reply["committed"] is False and reply["refused"] == joint.REFUSED_OVERLAP, reply
    assert SHARED in reply["error"] and _git(repo, "rev-parse", "HEAD").strip() == head


_BLOCK = "def f():\n    x = 1\n    return x\n"


def _with_block(text: str) -> str:
    rows = text.splitlines(keepends=True)
    return "".join(rows[:4]) + _BLOCK + "".join(rows[4:])


def _compose_run_a(repo: Path, head_text: str) -> tuple:
    """`compose_path` over SHARED for one run whose own image is BASE plus the block, with HEAD at `head_text`."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.git.git_dir import resolve_git_common_dir

    _advance(repo, SHARED, head_text)
    common = resolve_git_common_dir(repo)
    runs = [(A, _blob(repo, BASE), _blob(repo, _with_block(BASE)))]
    return joint.compose_path(repo, HeadView(repo, {SHARED}), common, SHARED, runs)


def test_a_run_hunk_already_at_head_in_shifted_context_composes_once(repo):
    head_text = _edit(_with_block(BASE), 1, "HEAD-ONE")
    data, why = _compose_run_a(repo, head_text)
    assert why is None
    assert data.decode("utf-8").replace("\r\n", "\n") == head_text


def test_a_run_hunk_only_partly_at_head_still_refuses_overlap(repo):
    data, why = _compose_run_a(repo, _edit(_with_block(BASE), 6, "    x = 2"))
    assert data is None and why.kind == joint.REFUSED_OVERLAP


def test_a_real_overlap_with_head_still_refuses_overlap(repo):
    rows = BASE.splitlines(keepends=True)
    data, why = _compose_run_a(repo, "".join(rows[:4]) + "other()\n" + "".join(rows[4:]))
    assert data is None and why.kind == joint.REFUSED_OVERLAP


def test_a_co_tenant_print_contributes_nothing_and_does_not_leave_the_run_partial(repo, leg):
    a_text = _edit(BASE, 1, "A-ONE")
    foreign = _edit(_edit(a_text, 8, "B-EIGHT"), 4, "FOREIGN")
    _pair(repo, a_text, BASE, foreign, record_b="typed")
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and not reply["partial"], reply
    assert {r["run_id"] for r in reply["landed"]} == {A, B}
    assert _git(repo, "show", f"HEAD:{SHARED}").replace("\r\n", "\n") == a_text
    assert halted_run._read(ask_contract.record_dir(repo, B))["status"] == "landed"


def test_a_path_every_withholder_prints_co_tenant_leaves_the_union_and_stays_unstaged(repo, leg):
    _pair(repo, BASE, BASE, _edit(BASE, 4, "PEER"), record_a="typed", record_b="typed")
    reply = _land(repo, [A, B])
    assert reply["committed"] is True and not reply["partial"], reply
    assert SHARED not in _commit_files(repo, reply["sha"])
    assert (repo / SHARED).read_text(encoding="utf-8").count("PEER") == 1


class _Proc:
    def __init__(self, code: int, out: str = ""):
        self.returncode, self.stdout, self.stderr = code, out, ""


def _stub_export(monkeypatch, outcomes: list):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    seen: list = []

    @contextlib.contextmanager
    def export(root, run_id, paths, leg=None, argv=(), members=()):
        seen.append((run_id, tuple(paths), tuple(argv), tuple(members)))
        yield Path(root)

    monkeypatch.setattr(cov, "clean_export", export)
    monkeypatch.setattr(joint, "_pytest_in", lambda root, dest, slug, seeds: outcomes.pop(0))
    return seen


def test_run_leg_one_export_over_the_union_and_green(monkeypatch, tmp_path):
    seen = _stub_export(monkeypatch, [_Proc(0, "1 passed")])
    assert joint.run_leg(tmp_path, "A+B", ["a.py", "b.py"], ["tests/test_x.py"])[0] == "green"
    assert [s[:2] for s in seen] == [("A-B", ("a.py", "b.py"))]


def test_run_leg_red_whose_ids_all_fail_at_head_is_pre_existing(monkeypatch, tmp_path):
    fail = "FAILED tests/test_x.py::test_a - boom\n1 failed"
    seen = _stub_export(monkeypatch, [_Proc(1, fail), _Proc(1, fail)])
    assert joint.run_leg(tmp_path, "A+B", ["a.py"], ["tests/test_x.py"])[0] == "pre_existing"
    assert len(seen) == 2 and seen[1][1] == ()
    assert seen[0][3] == seen[1][3] == ("A", "B")


def test_run_leg_red_with_an_id_that_passes_at_head_stays_red(monkeypatch, tmp_path):
    fail = "FAILED tests/test_x.py::test_a - boom\n1 failed"
    _stub_export(monkeypatch, [_Proc(1, fail), _Proc(0, "1 passed")])
    assert joint.run_leg(tmp_path, "A+B", ["a.py"], ["tests/test_x.py"])[0] == "red"


def test_an_ignored_record_scratch_path_in_a_withheld_set_never_blocks_the_landing(repo, leg):
    scratch = "state/warp/" + A + "/prompts/accept.md"
    (repo / ".gitignore").write_text("state/warp/\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "--", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    (repo / scratch).parent.mkdir(parents=True, exist_ok=True)
    (repo / scratch).write_text("prompt\n", encoding="utf-8", newline="\n")
    halted_withheld_index.add_run(repo, A, [SHARED, "a.py", scratch])
    reply = _land(repo, [A, B])
    assert reply["committed"] is True, reply
    assert scratch not in _commit_files(repo, reply["sha"])


def test_a_tracked_run_record_with_an_unwritten_print_never_blocks_the_landing(repo, leg):
    record = "state/warp/" + A + "-earlier/halted.json"
    (repo / record).parent.mkdir(parents=True, exist_ok=True)
    (repo / record).write_text("{}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "--", record)
    _git(repo, "commit", "-q", "-m", "record")
    _pair(repo, _edit(BASE, 1, "A"), _edit(BASE, 8, "B"), _edit(_edit(BASE, 1, "A"), 8, "B"))
    (repo / record).write_text('{"status": "halted"}\n', encoding="utf-8", newline="\n")
    halted_withheld_index.add_run(repo, A, [SHARED, "a.py", record])
    reply = _land(repo, [A, B])
    assert reply["committed"] is True, reply
    assert record not in _commit_files(repo, reply["sha"])


def test_run_leg_passes_the_member_ids_and_defaults_them_from_the_label(monkeypatch, tmp_path):
    seen = _stub_export(monkeypatch, [_Proc(0, "1 passed"), _Proc(0, "1 passed")])
    joint.run_leg(tmp_path, f"{A}+{B}", ["a.py"], ["tests/test_x.py"])
    joint.run_leg(tmp_path, "label", ["a.py"], ["tests/test_x.py"], ids=[A, B])
    assert [s[3] for s in seen] == [(A, B), (A, B)]


def test_run_leg_never_hands_the_joint_label_to_an_export_or_a_slug_as_a_path_segment(monkeypatch, tmp_path):
    fail = "FAILED tests/test_x.py::test_a - boom\n1 failed"
    seen = _stub_export(monkeypatch, [_Proc(1, fail), _Proc(1, fail)])
    slugs: list = []
    monkeypatch.setattr(joint, "_pytest_in", lambda root, dest, slug, seeds: slugs.append(slug) or _Proc(1, fail))
    joint.run_leg(tmp_path, f"{A}+{B}", ["a.py"], ["tests/test_x.py"])
    assert len(seen) == 2 and len(slugs) == 2
    assert all("+" not in s[0] and safe_id(s[0]) for s in seen)
    assert all("+" not in slug and safe_id(slug) for slug in slugs)
    assert seen[0][3] == (A, B)


def test_stage_never_hands_git_a_bare_ignored_run_record_directory(repo):
    from coordinator_core.authoring_leaks import HeadView

    (repo / ".gitignore").write_text("state/warp/\nscratch/warp/\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "--", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "state/warp" / A).mkdir(parents=True)
    (repo / "state/warp" / A / "note.md").write_text("x\n", encoding="utf-8", newline="\n")
    (repo / "scratch/warp").mkdir(parents=True)
    (repo / "scratch/warp/s.txt").write_text("x\n", encoding="utf-8", newline="\n")
    (repo / "a.py").write_text("a1\n", encoding="utf-8", newline="\n")
    paths = ["a.py", "state/warp", "state/warp/", "scratch/warp", f"state/warp/{A}/note.md"]
    index = repo / "private-index"
    problem = joint._stage(repo, {"composed": {}, "head": HeadView(repo, paths)}, paths, str(index))
    assert problem is None
    staged = _git(repo, "--no-pager", "diff", "--cached", "--name-only").split()
    assert staged == []
    env_listing = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=str(repo), capture_output=True, text=True,
        env={**__import__("os").environ, "GIT_INDEX_FILE": str(index)}, **no_console_creationflags(),
    ).stdout.split()
    assert env_listing == ["a.py"]


def test_the_bare_run_record_prefix_is_a_record_path_and_a_sibling_is_not():
    assert joint._is_record_path("state/warp") and joint._is_record_path("state/warp/x/y.md")
    assert joint._is_record_path("scratch/warp") and not joint._is_record_path("state/warpish.py")


def _overlay_repo(tmp_path):
    root = tmp_path / "overlay"
    root.mkdir()
    _git(root, "init", "-q")
    for rel, text in (("pkg/__init__.py", ""), ("pkg/peer.py", "def old():\n    return 1\n"), ("pkg/mine.py", "VALUE = 0\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    (root / "pkg/peer.py").write_text("def old():\n    return 1\n\n\ndef needed():\n    return 2\n", encoding="utf-8", newline="\n")
    (root / "pkg/mine.py").write_text("from pkg.peer import needed\n\nVALUE = needed()\n", encoding="utf-8", newline="\n")
    return root


def _per_run_records(monkeypatch, cov, owned: dict):
    """Record readers that raise for any id but a member's, as the real `measured_rev_record_path` does for `A+B`."""
    asked: list = []

    def reader(root, run_id):
        asked.append(run_id)
        if run_id not in owned:
            raise ValueError(f"run_id {run_id!r} is not a single safe path segment")
        return frozenset(owned[run_id])

    monkeypatch.setattr(cov, "_own_write_set", reader)
    monkeypatch.setattr(cov, "_kept_paths", lambda root, run_id: sorted(reader(root, run_id)))
    monkeypatch.setattr(cov, "_chain_own_paths", lambda root, run_id: frozenset())
    return asked


def test_a_joint_export_credits_the_union_of_each_members_own_paths(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    repo = _overlay_repo(tmp_path)
    asked = _per_run_records(monkeypatch, cov, {A: ["pkg/mine.py"], B: ["pkg/peer.py"]})
    with pytest.raises(cov.OwnDeltaMissing) as info:
        cov._check_overlay_imports(repo, ["pkg/mine.py"], run_id=f"{A}+{B}", members=[A, B])
    assert (info.value.run_id, info.value.path) == (B, "pkg/peer.py")
    assert set(asked) == {A, B} and f"{A}+{B}" not in asked


def test_a_joint_export_still_refuses_a_target_no_member_owns(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    repo = _overlay_repo(tmp_path)
    _per_run_records(monkeypatch, cov, {A: ["pkg/mine.py"], B: []})
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(repo, ["pkg/mine.py"], run_id=f"{A}+{B}", members=[A, B])


def test_a_joint_export_reads_real_member_records_without_the_safe_segment_advisory(tmp_path, capsys):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    repo = _overlay_repo(tmp_path)
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(repo, ["pkg/mine.py"], run_id=f"{A}+{B}", members=[A, B])
    assert "not a single safe path segment" not in capsys.readouterr().err
    with pytest.raises(ValueError, match="single safe path segment"):
        cov._kept_paths(repo, f"{A}+{B}")
