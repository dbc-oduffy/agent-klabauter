"""review.prep and `own_hunk_candidate.candidate` keep pre-stage lines that halted runs of a departed session left
apart from the refire's work and name them inherited; a live, unreadable, unhalted or ownerless sibling still refuses."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import land_run, own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261218T121459-aa11bb"
PARENT = "ask-20261218T110000-cc22dd"
SIB_A = "warp-2026-12-18-1bba15-1-sibling-a-20261218T120000-417cc6"
SIB_B = "warp-2026-12-18-2ccb26-1-sibling-b-20261218T120100-528dd7"
PATH = "pkg/tests/test_shared.py"
GONE = "sess-gone"
REFIRE_SESSION = "sess-refire"
ROWS = [f"value = {i % 3}" for i in range(800)]
INHERITED = [f"inherited_{k} = {k}" for k in range(16)]
STRAY = "stray_unrecorded = 1"
OWN = "own_line = 1"
LIVE: set = set()
AT = 100
OWN_AT = 700


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], input=data, capture_output=True, check=True, **no_console_creationflags()
    ).stdout.decode().strip()


def _text(lines: list) -> bytes:
    return ("\n".join(lines) + "\n").encode()


def _with(base: list, at: int, extra: list) -> list:
    return base[:at] + extra + base[at:]


HEAD_BYTES = _text(ROWS)


def _pre(extra: list | None = None) -> bytes:
    return _text(_with(ROWS, AT, extra if extra is not None else INHERITED))


def _tree(pre_lines: list) -> bytes:
    return _text(_with(pre_lines, OWN_AT + len(pre_lines) - len(ROWS), [OWN]))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / PATH).parent.mkdir(parents=True)
    (tmp_path / PATH).write_bytes(HEAD_BYTES)
    (tmp_path / "docs/plans").mkdir(parents=True)
    (tmp_path / "docs/plans/p.md").write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    live = LIVE
    live.clear()
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: type("F", (dict,), {"recorded_kind": None})({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (sid in live, "test"))
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {})
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.hunk_provenance._co_owner_live", lambda *a, **k: True, raising=False)
    return tmp_path


def _blob(repo: Path, data: bytes) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", data=data)


def _run(repo: Path, run_id: str, session: str | None, *, blob: bytes | None = None, pre: bytes | None = None,
         halted: bool = False, resumed_from: str | None = None, printed: bytes | None = None) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    if session:
        (rdir / "run-stage.json").write_text(json.dumps({"session_id": session, "submitter_session_id": session}), encoding="utf-8")
    if pre is not None:
        (rdir / "stage-dirt.json").write_text(json.dumps({"pre_stage": {PATH: _blob(repo, pre)}}), encoding="utf-8")
    if blob is not None:
        (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: _blob(repo, blob)}}}}), encoding="utf-8")
    if printed is not None:
        (rdir / "write_prints.json").write_text(json.dumps({PATH: _blob(repo, printed)}), encoding="utf-8")
    if halted:
        (rdir / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    if resumed_from:
        (rdir / "run.json").write_text(json.dumps({"resumed_from": resumed_from}), encoding="utf-8")
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [PATH]}), encoding="utf-8")
    return rdir


def _siblings(repo: Path, **kw) -> None:
    half_a = _text(_with(ROWS, AT, INHERITED[:8]))
    half_b = _text(_with(ROWS, AT, INHERITED[8:]))
    _run(repo, SIB_A, kw.pop("session_a", GONE), blob=half_a, halted=kw.pop("halted_a", True))
    _run(repo, SIB_B, kw.pop("session_b", GONE), blob=half_b, halted=kw.pop("halted_b", True))


def _refire(repo: Path, pre_lines: list | None = None) -> bytes:
    pre = _pre(pre_lines) if pre_lines is not None else _pre()
    tree = _tree(_with(ROWS, AT, pre_lines if pre_lines is not None else INHERITED))
    _run(repo, RUN, REFIRE_SESSION, blob=tree, pre=pre)
    (repo / PATH).write_bytes(tree)
    return tree


def _candidate(repo: Path, tree: bytes) -> dict:
    return ohc.candidate(repo, RUN, PATH, HEAD_BYTES, tree, declared=True)


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN, "base": _git(repo, "rev-parse", "HEAD"), "worktree": True,
            "plan_path": "docs/plans/p.md", "session_id": REFIRE_SESSION,
        },
        repo,
    )


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _added(frozen: str) -> list:
    return [ln[1:] for ln in frozen.splitlines() if ln.startswith("+") and not ln.startswith("+++")]


def test_the_fixture_is_too_coarse_to_split_against_head(repo: Path) -> None:
    _siblings(repo)
    tree = _refire(repo)
    assert _candidate(repo, tree).get("refused") != ohc.COARSE
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    assert rhc.exceeds_match_bound(ohc._key(HEAD_BYTES), ohc._key(tree))
    assert rhc.anchored_opcodes(ohc._key(HEAD_BYTES), ohc._key(tree), line_budget=rhc.MAX_DIFFLIB_LINES)[1]


def test_candidate_omits_the_inherited_lines_and_names_the_halted_runs(repo: Path) -> None:
    _siblings(repo)
    res = _candidate(repo, _refire(repo))
    assert res["bytes"] == _text(_with(ROWS, OWN_AT, [OWN]))
    owners = {e["owner"] for e in res["excluded"]}
    assert owners == {SIB_A, SIB_B} and all(e["inherited"] for e in res["excluded"])


def test_candidate_refuses_when_an_owner_session_is_live(repo: Path) -> None:
    _siblings(repo)
    LIVE.add(GONE)
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


def test_candidate_refuses_when_liveness_cannot_be_read(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _siblings(repo)

    def boom(sid, cwd=None):
        raise OSError("registry unreadable")

    monkeypatch.setattr(liveness, "session_live_with_basis", boom)
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


def test_candidate_refuses_a_sibling_that_is_not_halted(repo: Path) -> None:
    _siblings(repo, halted_a=False, halted_b=False)
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


def test_candidate_refuses_one_live_sibling_beside_a_departed_one(repo: Path) -> None:
    _siblings(repo, session_b="sess-live")
    LIVE.add("sess-live")
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and res["inherited"] == {SIB_A: 8}


def test_candidate_refuses_a_sibling_with_no_recorded_owner_session(repo: Path) -> None:
    _siblings(repo, session_a=None, session_b=None)
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT


def test_candidate_refuses_when_no_run_recorded_the_pre_stage_lines(repo: Path) -> None:
    _run(repo, SIB_A, GONE, blob=_text(_with(ROWS, 400, ["something_else = 1"])), halted=True)
    res = _candidate(repo, _refire(repo))
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and "inherited" not in res


def test_an_unrecorded_pre_stage_line_is_left_out_and_never_named_inherited(repo: Path) -> None:
    _siblings(repo)
    res = _candidate(repo, _refire(repo, INHERITED + [STRAY]))
    assert res["bytes"] == _text(_with(ROWS, OWN_AT, [OWN]))
    stray = [e for e in res["excluded"] if e.get("pre_stage")]
    assert len(stray) == 1 and stray[0]["owner"] == "pre-stage" and not stray[0].get("inherited")
    assert {e["owner"] for e in res["excluded"] if e.get("inherited")} == {SIB_A, SIB_B}


def test_candidate_keeps_a_lineage_parents_recorded_lines_as_the_runs_own(repo: Path) -> None:
    _siblings(repo)
    parent_line = "parent_line = 1"
    with_parent = _text(_with(ROWS, 300, [parent_line]))
    pre_child = _text(_with(_with(ROWS, 300, [parent_line]), AT, INHERITED))
    _run(repo, PARENT, REFIRE_SESSION, blob=with_parent, pre=_pre(), halted=True)
    tree = _text(_with(_with(_with(ROWS, 300, [parent_line]), AT, INHERITED), OWN_AT + 17, [OWN]))
    _run(repo, RUN, REFIRE_SESSION, blob=tree, pre=pre_child, resumed_from=PARENT)
    (repo / PATH).write_bytes(tree)
    res = _candidate(repo, tree)
    assert res["bytes"] == _text(_with(_with(ROWS, 300, [parent_line]), OWN_AT + 1, [OWN]))


def test_review_prep_proceeds_past_inherited_lines_and_names_them(repo: Path) -> None:
    _siblings(repo)
    _refire(repo)
    reply = _prep(repo)
    assert reply["error"] is None, reply
    frozen = _frozen(reply)
    assert OWN in _added(frozen) and not set(INHERITED) & set(_added(frozen))
    inherited = [h for h in reply["shared_hunks"] if h["outcome"] == "inherited"]
    assert [h["path"] for h in inherited] == [PATH]
    assert set(inherited[0]["owner"].split(",")) == {SIB_A, SIB_B}


def test_review_prep_proceeds_when_the_refire_has_a_lineage_parent_naming_the_path(repo: Path) -> None:
    _siblings(repo)
    parent_line = "parent_line = 1"
    pre_child = _text(_with(_with(ROWS, 300, [parent_line]), AT, INHERITED))
    _run(repo, PARENT, REFIRE_SESSION, blob=_text(_with(ROWS, 300, [parent_line])), pre=_pre(), halted=True)
    tree = _text(_with(_with(_with(ROWS, 300, [parent_line]), AT, INHERITED), OWN_AT + 17, [OWN]))
    _run(repo, RUN, REFIRE_SESSION, blob=tree, pre=pre_child, resumed_from=PARENT)
    (repo / PATH).write_bytes(tree)
    reply = _prep(repo)
    assert reply["error"] is None, reply
    added = _added(_frozen(reply))
    assert OWN in added and parent_line in added and not set(INHERITED) & set(added)
    assert any(h["outcome"] == "inherited" for h in reply["shared_hunks"])


def test_review_prep_still_refuses_when_the_sibling_owner_is_live(repo: Path) -> None:
    _siblings(repo)
    LIVE.add(GONE)
    _refire(repo)
    reply = _prep(repo)
    assert reply["error"], reply
