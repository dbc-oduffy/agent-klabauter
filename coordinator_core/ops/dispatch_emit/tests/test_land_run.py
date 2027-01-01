"""land_run.foreign_halted_withheld: a hold that cannot be computed holds every wanted path.

Also the review_reverify peer-withheld keep, the halted-record review-edit hold, and the hunk differ's process-time bound on a land_run.py-sized file (`own_hunk_stage`, `run_hunk_claims`).
"""

import difflib
import time

from coordinator_core.ops.dispatch_emit import land_run, own_hunk_stage, run_hunk_claims
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401  (fixture)
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import repo  # noqa: F401  (fixture)
from coordinator_core.ops.tests.test_review_reverify import BASE, PREFIX, SESSION, world  # noqa: F401  (fixture)

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

_LINES = 4000
_BAR_SECONDS = 0.15  # DR-344 bar is 500ms; process time, never wall clock


def _big_pair() -> tuple[list[bytes], list[bytes]]:
    """Repetitive lines (the quadratic case: untrimmed this costs ~280ms) with two nearby edits."""
    old = [f"    v{i % 3}\n".encode() for i in range(_LINES)]
    new = list(old)
    new[_LINES // 2] = b"edited\n"
    new[_LINES // 2 + 200:_LINES // 2 + 200] = [b"inserted\n"]
    return old, new


def test_hunks_of_a_large_file_stays_well_under_the_bar_in_process_time() -> None:
    old, new = _big_pair()
    start = time.process_time()
    hunks = own_hunk_stage._hunks_of("big.py", old, new)
    spent = time.process_time() - start
    assert len(hunks) == 2, hunks
    assert spent < _BAR_SECONDS, spent


def test_delta_spans_of_a_large_file_stays_well_under_the_bar_in_process_time() -> None:
    old, new = _big_pair()
    start = time.process_time()
    spans = run_hunk_claims._delta_spans(old, new)
    spent = time.process_time() - start
    assert len(spans) == 2, spans
    assert spent < _BAR_SECONDS, spent


def _edited_world(root, monkeypatch) -> list[str]:
    from coordinator_core.ops.tests.test_review_reverify import _ledger, _row

    (root / "tests/test_plain.py").write_text("def test_p():\n    assert nope\n", encoding="utf-8")
    return _ledger(monkeypatch, _row("F1", "tests/test_plain.py", "    assert True\n", "    assert nope\n"))


def test_probe_open_with_an_empty_run_id_still_reads_the_halted_holds(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import review_reverify as rr

    root, _orig, _ = world
    sidecars = _edited_world(root, monkeypatch)
    seen = {}

    def held(_root, run_id, _plan, paths):
        seen["run_id"] = run_id
        return {p: "other-halted" for p in paths}

    monkeypatch.setattr(land_run, "foreign_halted_withheld", held)
    out = rr.review_reverify(
        root, base=BASE, slice_prefix=PREFIX, session_id=SESSION, failing=["tests/test_plain.py::test_p"],
        sidecars=sidecars, probe="open", run_id="",
    )
    assert seen == {"run_id": None}
    assert "tests/test_plain.py" in out["error"] and out["probed"] == []


def test_revert_keeps_a_path_a_halted_peer_withholds(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import review_reverify as rr

    root, _orig, _ = world
    sidecars = _edited_world(root, monkeypatch)
    edited = (root / "tests/test_plain.py").read_text(encoding="utf-8")
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda _r, _id, _p, paths: {p: "peer" for p in paths})
    out = rr.review_reverify(
        root, base=BASE, slice_prefix=PREFIX, session_id=SESSION, failing=["tests/test_plain.py::test_p"],
        sidecars=sidecars, run_id="me",
    )
    assert out["reverted"] == []
    assert [k["findings"][0]["reason"] for k in out["kept"]] == ["peer-withheld"]
    assert (root / "tests/test_plain.py").read_text(encoding="utf-8") == edited


def test_changed_opcodes_match_the_untrimmed_differ_on_a_small_file() -> None:
    old = [b"a\n", b"b\n", b"c\n", b"d\n", b"e\n"]
    new = [b"a\n", b"B\n", b"c\n", b"d\n", b"e\n", b"f\n"]
    full = [
        op for op in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if op[0] != "equal"
    ]
    assert run_hunk_claims.changed_opcodes(old, new) == full
    assert run_hunk_claims.changed_opcodes(old, old) == []


def _grade_partial(tmp_path, report_text, reverify, held=frozenset(), review_ok: bool = True):
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit

    (tmp_path / "r.md").write_text(report_text, encoding="utf-8")
    chunk = ChunkCommit(id="C1", title="t", paths=("a.py",), report="r.md")
    review = {
        "prep": {"slice_files": ["a.py"]}, "integration": {"unresolved": [], "confinement_violations": []},
        "reverify": reverify,
    } if review_ok else {"reverify": reverify}
    return land_run._grade(
        tmp_path, SimpleNamespace(chunks=(chunk,)), {"C1"}, review, None, None, set(held), None, None, None, None, {},
    )


_PASS = {"status_before": "pass", "status_after": "pass", "failing": []}
_NO_TESTS = "PARTIAL: C1\nNot done: pytest not run; the likeness pytest fence bars the executor from running tests.\n"


def test_partial_for_no_tests_is_credited_when_a_passing_reverify_covers_its_paths(tmp_path: Path) -> None:
    out = _grade_partial(tmp_path, _NO_TESTS, _PASS)
    assert out["C1"].startswith("reverify-covered")


def test_partial_with_real_unfinished_work_is_still_withheld(tmp_path: Path) -> None:
    work = _NO_TESTS + "Not done: the retry branch of land() is unimplemented.\n"
    assert _grade_partial(tmp_path, work, _PASS) == {}
    assert _grade_partial(tmp_path, "PARTIAL: C1\nNot done: parser rewrite.\n", _PASS) == {}
    mixed = "PARTIAL: C1\nNot done: the retry branch is unimplemented; pytest not run.\n"
    assert _grade_partial(tmp_path, mixed, _PASS) == {}


def test_no_tests_partial_stays_withheld_without_a_clean_passing_reverify_or_when_held(tmp_path: Path) -> None:
    assert _grade_partial(tmp_path, _NO_TESTS, {"status_after": "fail", "failing": ["t.py::x"]}) == {}
    assert _grade_partial(tmp_path, _NO_TESTS, {"status_after": "pass", "failing": ["t.py::x"]}) == {}
    assert _grade_partial(tmp_path, _NO_TESTS, {"status_after": "indeterminate"}) == {}
    assert _grade_partial(tmp_path, _NO_TESTS, None) == {}
    assert _grade_partial(tmp_path, _NO_TESTS, _PASS, review_ok=False) == {}
    assert _grade_partial(tmp_path, _NO_TESTS, _PASS, held={"C1"}) == {}


def test_foreign_halted_withheld_unreadable_record_dir_holds_every_wanted_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    def _boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", _boom)
    held = land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py", "", "y.py"])
    assert held == {"x.py": "unreadable-halt-record", "y.py": "unreadable-halt-record"}


def test_foreign_halted_withheld_malformed_record_holds_every_wanted_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    def _bad(*_a, **_k):
        raise ValueError("malformed")

    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", _bad)
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py"]) == {"x.py": "unreadable-halt-record"}


def _recent_run_dir(root, suffix):
    from datetime import datetime, timedelta, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=60)).strftime("%Y%m%dT%H%M%S")
    path = root / RECORD_DIR_ROOT / f"ask-{stamp}-{suffix}"
    path.mkdir(parents=True)
    return path


def test_foreign_halted_withheld_corrupt_halt_marker_holds_every_wanted_path(tmp_path: Path) -> None:
    (_recent_run_dir(tmp_path, "bbbbbb") / "halted.json").write_text("{not json", encoding="utf-8")
    held = land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py", "y.py"])
    assert held == {"x.py": "unreadable-halt-record", "y.py": "unreadable-halt-record"}


def test_foreign_halted_withheld_corrupt_marker_with_clear_index_entry_is_not_opened(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    run_dir = _recent_run_dir(tmp_path, "bbbbbb")
    (run_dir / "halted.json").write_text("{not json", encoding="utf-8")
    halted_withheld_index.add_run(tmp_path, run_dir.name, ["other.txt"])
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py"]) == {}
    (run_dir / "halted.json").write_text("{not json", encoding="utf-8")
    halted_withheld_index.add_run(tmp_path, run_dir.name, ["x.py"])
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py"]) == {"x.py": "unreadable-halt-record"}


def test_foreign_halted_withheld_non_object_halt_marker_holds(tmp_path: Path) -> None:
    (_recent_run_dir(tmp_path, "bbbbbb") / "halted.json").write_text("[1]", encoding="utf-8")
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py"]) == {"x.py": "unreadable-halt-record"}


def test_foreign_halted_withheld_absent_halt_marker_holds_nothing(tmp_path: Path) -> None:
    _recent_run_dir(tmp_path, "bbbbbb")
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, ["x.py"]) == {}


def test_foreign_halted_withheld_no_wanted_paths_holds_nothing_even_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *_a, **_k: (_ for _ in ()).throw(OSError("x")))
    assert land_run.foreign_halted_withheld(tmp_path, "run-a", None, []) == {}


def _review_edit_halt_commit(repo, monkeypatch, holder):
    from coordinator_core.ops.dispatch_emit import review_edits
    from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (
        RUN, _call, _landed, _write_record,
    )

    _write_record(repo, RUN)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "twin.py").write_text("# reviewed\n", encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *a, **k: {"pkg/twin.py": "agent-1"})
    monkeypatch.setattr(land_run, "foreign_halted_withheld", holder)
    out = _call(repo)
    return out, "pkg/twin.py" in _landed(repo, out, "--name-only")


def test_halted_record_does_not_stage_a_review_edit_another_run_holds(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    out, landed = _review_edit_halt_commit(
        repo, monkeypatch, lambda _r, _id, _p, paths: {p: "peer-run" for p in paths if p == "pkg/twin.py"}
    )
    assert not landed, out
    assert "pkg/twin.py" in out["review_edits_unlanded"], out


def test_halted_record_keeps_a_review_edit_no_run_holds_in_the_tree(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """A halt commit lands the record only; an unheld review edit stays for the refire (040758b972)."""
    from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_RUN_REASON

    out, landed = _review_edit_halt_commit(repo, monkeypatch, lambda _r, _id, _p, paths: {})
    assert not landed, out
    assert out["review_edits_unlanded"] == {"pkg/twin.py": HALT_RUN_REASON}, out


def test_a_co_declared_hold_on_an_inherited_path_is_recorded_as_provenance_and_lands(product_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """A co-declared peer path is provenance whether or not it is inherited; the landing commits."""
    from coordinator_core.ops.dispatch_emit import peer_hunk_gate
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_refire_inherits_withheld_scope as refire
    from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
    from coordinator_core.session import touch_record

    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: True)
    root = product_repo
    refire._stage(root)
    refire._predecessor_halt(root, refire.PRED, {refire.INHERITED: refire.HALT_REASON})
    refire._predecessor_halt(root, refire.FOREIGN, {refire.INHERITED: refire.HALT_REASON})
    foreign_dir = f"{refire.RECORD_DIR_ROOT}/{refire.FOREIGN}"
    prod._write(root, f"{foreign_dir}/manifest.json", '{"rows": [{"id": "F1", "writes": ["%s"]}]}' % refire.INHERITED)
    prod._write(root, f"{foreign_dir}/run.json", '{"sizing_rel": "state/sizings/other.yaml"}')

    out = prod._land(root, resume_ledger=refire._resume(), inline_review=reviewed())

    assert out.get("refused") is None, out
    assert out.get("committed") is True, out
    assert [e for e in out.get("provenance") or [] if e["reason"] == peer_hunk_gate.PEER_HUNKS_CO_DECLARED], out


_PRE_SEED = "".join(f"line{i}\n" for i in range(1, 13))
_PRE_FIX = _PRE_SEED.replace("line4\n", "fixed-four\n")
_PRE_REL = "pkg/guard.py"


def _declare_two_paths(root, first, second) -> None:
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod

    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="t1", paths=(first, second)),), plan_path=prod.PLAN
    )
    prod._write(root, prod.SCRIPT, "// emitted\n" + render_marker(request) + "\n")


def test_product_dirty_declared_write_left_after_landing_is_reported_with_its_path(product_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """A declared product write dirty after the commit and not landed names its path in product_residue and error."""
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod

    prod._author(product_repo, "src/a.py", "a = 1\n")
    _declare_two_paths(product_repo, "src/a.py", "src/late.py")
    prod._record_dir(product_repo)
    monkeypatch.setattr(
        land_run, "_reap_measured_export",
        lambda root, run: prod._write(root, "src/late.py", "late = 1\n"),
    )

    out = prod._land(product_repo)

    assert out["committed"] is True, out
    assert out["product_residue"] == {"src/late.py": "product_dirty"}, out
    assert out["ok"] is False
    assert "src/late.py" in out["error"]


def test_product_dirty_landed_declared_write_reports_no_product_residue(product_repo) -> None:
    """The other side: every declared write landed, so the reply carries no product_residue and no error."""
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod

    prod._author(product_repo, "src/a.py", "a = 1\n")
    prod._declare(product_repo, "src/a.py")
    prod._record_dir(product_repo)

    out = prod._land(product_repo)

    assert out["committed"] is True, out
    assert "product_residue" not in out and out["error"] is None, out


from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo as ask_run_repo  # noqa: E402,F401


def _stage_pre_existing_measured(root, rig) -> None:
    """a.py tracked with a pre-existing dirty hunk the run never touched; its manifest baselines the
    dirty bytes and the measured-rev record carries the dirty blob."""
    import json

    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit import write_baseline as wb
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, measured_rev_record_path

    rig._write(root, "a.py", _PRE_SEED)
    rig._git(root, "add", "a.py")
    rig._git(root, "commit", "-q", "-m", "seed a")
    rig._put(root, "a.py", _PRE_FIX)
    manifest_rel = f"{RUN_DIR_ROOT}/{rig.RUN}/manifest.json"
    data = json.loads((root / manifest_rel).read_text(encoding="utf-8"))
    data["write_baseline"] = wb.capture(root, ["a.py"])
    (root / manifest_rel).write_text(json.dumps(data), encoding="utf-8")
    record = measured_rev_record_path(root, rig.RUN)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps({
            "sha": "0" * 40, "base_sha": "0" * 40, "paths": ["a.py"], "removed": [], "tree": "0" * 40,
            "blobs": {"a.py": commit.checkin_blob_sha(root, "a.py")},
        }),
        encoding="utf-8",
    )


def test_land_run_refuses_a_measured_pre_existing_hunk_the_run_never_wrote(ask_run_repo) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_ask_run_product_commit as rig

    root = ask_run_repo
    _stage_pre_existing_measured(root, rig)

    landed = rig._call(root)

    assert landed.get("refused") == land_run.NO_RECORD_OF_A_WRITE and landed["committed"] is False, landed
    assert "a.py" in landed["error"] and "accept_blobs" in landed["error"], landed


def test_land_run_does_not_refuse_a_peer_drift_on_a_pre_existing_hunk_the_run_never_changed(ask_run_repo) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_ask_run_product_commit as rig

    root = ask_run_repo
    _stage_pre_existing_measured(root, rig)
    rig._put(root, "a.py", _PRE_FIX.replace("line9\n", "late-nine\n"))

    out = rig._call(root)

    assert out["refused"] == land_run.NO_RECORD_OF_A_WRITE, out
    assert "late-nine" not in rig._git(root, "show", "HEAD:a.py")


# ---- tranche chain hand-off --------------------------------------------------------------------


def _tranche_script(root, passes) -> str:
    from coordinator_core.ops.dispatch_emit import tranche_chain

    inv = root / "inv-t1.md"
    inv.write_text("record\n", encoding="utf-8")
    (root / "inv.md").write_text("base record\n", encoding="utf-8")
    spine = root / "run1.md"
    spine.write_text(
        "---\nderived_from: mise inventory record\n---\nDerived from `inv-t1.md` by `dispatch.emit --inventory`\n",
        encoding="utf-8",
    )
    spine.write_text(tranche_chain.stamp_tranche_state(spine.read_text(encoding="utf-8"), 28, passes), encoding="utf-8")
    (root / "run1.workflow.mjs").write_text("//\n", encoding="utf-8")
    return "run1.workflow.mjs"


def _landed(root, monkeypatch, script, reply=None, **params):
    from coordinator_core.ops.dispatch_emit import tranche_chain

    spawns = []
    monkeypatch.setattr(tranche_chain, "_spawn_detached", lambda *a: spawns.append(a))
    land_run._chain_landed_tranche(
        root, {"run_id": "run1", "script_path": script, "incomplete_chunks": [], **params},
        {"committed": True, "sha": "a" * 40, **(reply or {})},
    )
    return spawns


def test_landing_a_tranche_with_passes_remaining_spawns_exactly_one_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _landed(tmp_path, monkeypatch, _tranche_script(tmp_path, 2))

    assert len(spawns) == 1
    assert spawns[0][1] == "run1" and spawns[0][2]["row_budget"] == 28
    assert spawns[0][2]["inventory_path"].endswith("inv.md")


def test_landing_the_last_tranche_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _landed(tmp_path, monkeypatch, _tranche_script(tmp_path, 0)) == []


@pytest.mark.parametrize(
    "reply, params",
    [
        ({"already_landed": True}, {}),
        ({"refused": "unreviewed"}, {}),
        ({"stranded": {"C1": ["a.py"]}}, {}),
        ({}, {"incomplete_chunks": ["C2"]}),
    ],
)
def test_a_halted_partial_or_repeat_land_never_chains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply, params) -> None:
    assert _landed(tmp_path, monkeypatch, _tranche_script(tmp_path, 2), reply, **params) == []


def test_chain_run_records_the_next_run_and_a_failure_in_tranche_chain_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from coordinator_core.ops.dispatch_emit import ask_contract, tranche_chain

    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run_id: tmp_path / "rec" / run_id)
    fired = []
    ok = tranche_chain.run_chain(
        tmp_path, "run1", {"row_budget": 28},
        emit=lambda root, req: {"path": "x/run2.workflow.mjs", "ok": True, "run_id": "run2"},
        fire=lambda *a: fired.append(a),
    )
    assert ok == {"chained": "run2", "chain_error": None} and len(fired) == 1
    assert json.loads((tmp_path / "rec/run1/tranche-chain.json").read_text()) == {"chained": "run2", "chain_error": None}

    def boom(root, req):
        raise RuntimeError("no emit")

    bad = tranche_chain.run_chain(tmp_path, "run1", {}, emit=boom, fire=lambda *a: None)
    assert bad["chained"] is None and "no emit" in bad["chain_error"]
    assert "no emit" in json.loads((tmp_path / "rec/run1/tranche-chain.json").read_text())["chain_error"]


def _record_for_p(tmp_path, text):
    from coordinator_core.git import commit

    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / "p.py").write_text(text, encoding="utf-8", newline="")
    return {"blobs": {"p.py": commit.checkin_blob_sha(tmp_path, "p.py")}, "removed": []}


def test_no_change_drops_only_the_paths_the_run_never_changed(tmp_path: Path) -> None:
    record = _record_for_p(tmp_path, "x = 1\n")
    (tmp_path / "p.py").write_text("x = 2\n", encoding="utf-8", newline="")
    seen: list = []

    def never_changed(paths):
        seen.append(list(paths))
        return []

    assert land_run._measured_mismatch(tmp_path, record, ["p.py"], [], {}, no_change=never_changed) == ["p.py"]
    assert seen == [["p.py"]]
    assert land_run._measured_mismatch(tmp_path, record, ["p.py"], [], {}, no_change=lambda paths: ["p.py"]) == []


def test_run_made_no_change_keeps_a_path_out_when_it_cannot_prove_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"p.py": "a" * 40}
    assert land_run._run_made_no_change(tmp_path, "run1", None, None)(["p.py"]) == []
    assert land_run._run_made_no_change(tmp_path, None, base, None)(["p.py"]) == []
    assert land_run._run_made_no_change(tmp_path, "run1", base, None)(["other.py"]) == []
    assert land_run._run_made_no_change(tmp_path, "run1", base, None)(["p.py"]) == []


def test_run_made_no_change_separates_an_own_hunk_from_peer_bytes_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_dir, git_objects
    from coordinator_core.ops.dispatch_emit import drift_attribution

    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: tmp_path)
    monkeypatch.setattr(
        drift_attribution, "run_recorded_blobs", lambda rdir, wanted: {p: ["b" * 40] for p in wanted},
    )
    monkeypatch.setattr(git_objects, "read_object", lambda common, sha: ("blob", b"bytes"))
    base = {"own.py": "a" * 40, "peer.py": "a" * 40}
    monkeypatch.setattr(land_run, "_own_hunks", lambda root, p, b, data: ["hunk"] if p == "own.py" else [])
    never = land_run._run_made_no_change(tmp_path, "run1", base, lambda paths: [])
    assert never(["own.py", "peer.py"]) == ["peer.py"]
    written = land_run._run_made_no_change(tmp_path, "run1", base, lambda paths: ["peer.py"])
    assert written(["own.py", "peer.py"]) == []


def test_prior_pass_sessions_walks_the_resumed_chain_only_when_the_run_has_a_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    walked = []
    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda root, rid: walked.append(rid) or [])
    assert land_run._prior_pass_sessions(tmp_path, "run-no-ledger") == set()
    assert walked == []
    ledger = record_dir(tmp_path, "run-ledger")
    ledger.mkdir(parents=True)
    (ledger / "run.json").write_text("{}", encoding="utf-8")
    land_run._prior_pass_sessions(tmp_path, "run-ledger")
    assert walked == ["run-ledger"]


def test_a_post_commit_gap_downgrades_the_reply_but_never_rewrites_the_committed_note(monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as _tcl
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_subject_rows_declared_writes_land as _fx

    rewrites: list = []
    monkeypatch.setattr(_tcl, "rewrite_note_verdicts", lambda *a, **k: rewrites.append(a))
    root = _fx.repo.__wrapped__(tmp_path, monkeypatch)
    _fx._left_dirty(monkeypatch, _fx.CODE_THREE)
    out = _fx._land(root, checkpoint=False, held="", monkeypatch=monkeypatch, manifest_extra=_fx.CODE_THREE)

    assert out["ledger_partial"] == {"R1": [_fx.CODE_THREE]}, out
    assert rewrites == [], rewrites


from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import halted  # noqa: E402,F401  (fixture)
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo as pc_repo  # noqa: E402,F401  (fixture)


def _foreign_red_land(halted, monkeypatch, failing):
    """Drive `_land_inner` with a red overlay whose failing nodes are `failing`, the reach dirt held by a peer run."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit import measured_rev as mr
    from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2
    from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
    from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
        FIXTURE, LANDING, _VERDICT, _track_fixture,
    )
    from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
    from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

    _track_fixture(halted)
    resume, token = _stage(halted)
    measured = mr.measured_rev(RUN2, LANDING, repo_root=halted)
    cov.write_verdict(halted, RUN2, measured, cov.OverlayVerdict("green", "seam", ("t/x.py",)))
    _write(halted, FIXTURE, '{"a": 9, "dirty": true}\n')
    nodes = tuple(n.format(f=FIXTURE) for n in failing)
    monkeypatch.setattr(cov, "check_verdict", lambda *a, **k: cov.OverlayVerdict("red", "1 failed", ("t/x.py",), failing=nodes))
    monkeypatch.setattr(land_run, "_split_reach_dirt", lambda *a, **k: ({}, {FIXTURE: "e7c174"}))
    return _terminal_with(halted, token, resume, _VERDICT)


class TestForeignRedOverlay:
    @pytest.fixture(autouse=True)
    def _isolated_system_temp(self, tmp_path, monkeypatch):
        import tempfile

        (tmp_path / "systemp").mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))

    @pytest.fixture
    def repo(self, pc_repo):  # noqa: F811  (the product-commit repo `halted` builds on)
        return pc_repo

    def test_a_red_overlay_failing_only_in_a_peer_held_file_lands_with_the_advisory(self, halted, monkeypatch) -> None:
        result = _foreign_red_land(halted, monkeypatch, ["{f}::test_peer"])

        assert result["committed"] is True, result
        assert "every failing node is another run uncommitted work" in result["clean_overlay_verify"]["advisory"]

    def test_a_red_overlay_with_one_failing_node_outside_the_peer_file_still_refuses(self, halted, monkeypatch) -> None:
        result = _foreign_red_land(halted, monkeypatch, ["{f}::test_peer", "t/test_own.py::test_own"])

        assert result["committed"] is False
        assert result["refused"] == "verify-overlay-red", result


def test_red_is_foreign_runs_refuses_a_mixed_own_and_foreign_failing_set() -> None:
    foreign = {"tests/test_peer.py": "peer-run", "tests/test_dirt.py": "unattributed"}
    assert land_run._red_is_foreign_runs(["tests/test_peer.py::test_a"], foreign) is True
    assert land_run._red_is_foreign_runs(["tests/test_peer.py::test_a", "tests/test_own.py::test_b"], foreign) is False
    assert land_run._red_is_foreign_runs(["tests/test_dirt.py::test_c"], foreign) is False
    assert land_run._red_is_foreign_runs([], foreign) is False


def _upstream_land(
    repo, monkeypatch, *, local: int, remote: int, tracked: bool = True, clash: bool = False, blocked: bool = False,
) -> dict:
    """Land a declared write on *repo* after `local` unique commits and `remote` origin commits."""
    from coordinator_core.ops.dispatch_emit import land_stamp_ancestry
    from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as p
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    monkeypatch.setattr(land_stamp_ancestry, "live_stamp_sha", lambda: None)
    origin = ub.give_upstream(repo, repo.parent) if tracked else None
    for n in range(local):
        if clash:  # a local commit that conflicts with origin's o0, so the land ref stays diverged
            (repo / "o0").write_text("local clash\n", encoding="utf-8", newline="\n")
            ub.git(repo, "add", "o0")
            ub.git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", f"local-{n}")
        else:
            ub.commit(repo, f"local-{n}")
    for n in range(remote):
        ub.origin_advances(repo, origin, repo.parent, f"o{n}")
    if blocked:  # untracked bytes on an incoming path, so the fast-forward cannot run
        (repo / "o0").write_text("untracked blocker\n", encoding="utf-8", newline="\n")
    p._author(repo, "src/a.py", "a = 1\n")
    p._declare(repo, "src/a.py")
    p._record_dir(repo)
    return p._land(repo)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_land_flags_a_diverged_land_ref_in_the_reply_and_commits_on_the_local_tip(product_repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    out = _upstream_land(product_repo, monkeypatch, local=1, remote=2, clash=True)

    assert out["committed"] is True and out["refused"] is None, out
    flag = out["land_ref"]
    assert flag["state"] == "diverged" and (flag["ahead"], flag["behind"]) == (1, 2)
    assert "1 ahead of and 2 behind" in flag["verdict"] and flag["upstream"] in flag["verdict"]
    assert flag["remedy"]
    assert ub.git(product_repo, "log", "-1", "--format=%s", "HEAD~1") == "local-0"
    assert ub.git(product_repo, "show", "HEAD:src/a.py") == "a = 1"
    assert (product_repo / "o0").read_text(encoding="utf-8") == "local clash\n"
    assert not (product_repo / "o1").exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_land_fast_forwards_a_land_ref_behind_its_upstream_then_commits_on_the_tip(product_repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    out = _upstream_land(product_repo, monkeypatch, local=0, remote=2)

    assert out["committed"] is True, out
    assert (product_repo / "o1").is_file()
    assert ub.git(product_repo, "log", "-1", "--format=%s", "HEAD~1") == "o1"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_land_refuses_a_behind_land_ref_whose_fast_forward_fails(product_repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_upstream_behind as ub

    out = _upstream_land(product_repo, monkeypatch, local=0, remote=1, blocked=True)

    assert out["refused"] == "land-ref-behind-upstream" and out["committed"] is False, out
    assert ub.git(product_repo, "rev-parse", "HEAD") == ub.git(product_repo, "rev-parse", "@{u}~1")
    assert (product_repo / "o0").read_bytes() == b"untracked blocker\n"


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("tracked,local", [(True, 0), (True, 2), (False, 0)])
def test_land_with_an_up_to_date_ahead_or_untracked_land_ref_commits(product_repo, monkeypatch, tracked, local) -> None:
    out = _upstream_land(product_repo, monkeypatch, local=local, remote=0, tracked=tracked)

    assert out["committed"] is True, out


def _wired_landing(tmp_path, monkeypatch, command: str) -> tuple[dict, dict]:
    """Drive land_run's post-landing writeback with one `wired: true` verdict item citing `command`."""
    from types import SimpleNamespace

    import yaml

    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl, run_landing, wired_check

    rel = "state/sizings/2026-11/s.yaml"
    (tmp_path / "state" / "sizings" / "2026-11").mkdir(parents=True)
    (tmp_path / ".git").mkdir()
    (tmp_path / "ok.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (tmp_path / "bad.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
    row = {"id": "R1", "source_text": "wire it", "anchor": "wire it", "surface": "cli", "status": "open",
           "claimed_by": ["docs/plans/p.md"], "wired": False, "met_by": []}
    (tmp_path / rel).write_text(yaml.safe_dump({
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "requirement_register": {"rows": [row]},
    }, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(wired_check.census, "tracked_targets", lambda root, cands: frozenset(c for c in cands if c.endswith(".py")))
    monkeypatch.setattr(rl, "WIRED_RERUN_BUDGET_S", 30.0)
    book = SimpleNamespace(receipts=[], receipt_error=None, review_land=None, resolves=None, onboarded=False, outcome_run=None,
                           ledger=SimpleNamespace(sizing_rel=rel))
    verdict = {"items": [{"id": "R1", "status": "met", "wired": True, "command": command, "observed": "ran"}]}
    out = run_landing._after_landing(
        tmp_path, {"ledger_verdict": verdict, "inline_review": None}, SimpleNamespace(plan_path=None), book,
        {}, set(), [], "abc1234", "run-1")
    return out, rr.read_register((tmp_path / rel).read_text(encoding="utf-8")).rows[0]


def test_land_reports_a_failing_wired_command_as_demoted_and_writes_the_row_partial(tmp_path, monkeypatch) -> None:
    out, row = _wired_landing(tmp_path, monkeypatch, "python bad.py")

    assert "requirements_writeback_error" not in out
    assert out["wired_demoted"] == [{"id": "R1", "command": "python bad.py", "reason": "exit 3"}]
    assert row["wired"] is False and row["status"] == "partial"


def test_land_keeps_a_passing_wired_command_wired_and_met(tmp_path, monkeypatch) -> None:
    out, row = _wired_landing(tmp_path, monkeypatch, "python ok.py")

    assert "wired_demoted" not in out
    assert "requirements_writeback_error" not in out
    assert row["wired"] is True and row["status"] == "met"


@pytest.mark.parametrize("command", ["python -m pytest ok.py", "coordinator-invoke dispatch.land_run"])
def test_land_demotes_an_inadmissible_wired_command_without_running_it(tmp_path, monkeypatch, command) -> None:
    out, row = _wired_landing(tmp_path, monkeypatch, command)

    assert "requirements_writeback_error" not in out
    assert out["wired_demoted"][0]["reason"] == "not-rerunnable-at-land"
    assert row["wired"] is False and row["status"] == "partial"


def test_remeasure_stale_gap_remeasures_only_a_stale_reason_with_a_missing_test_leg_review(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import measured_rev

    calls = []
    monkeypatch.setattr(measured_rev, "remeasure_reason", lambda run_dir, root: calls.append((run_dir, root)))
    no_review = {"wave_not_run": [{"agent_type": land_run.TEST_LEG_AGENT_TYPE, "reason": "timed out"}]}

    assert land_run.remeasure_stale_gap("measured-rev-drift: a.py", no_review, tmp_path, tmp_path) is None
    assert land_run.remeasure_stale_gap("measure_unavailable: a.py", no_review, tmp_path, tmp_path) is None
    assert len(calls) == 2
    # Refused sides: another reason, or a test leg that did return a review, is never re-measured.
    assert land_run.remeasure_stale_gap("other-reason", no_review, tmp_path, tmp_path) == "other-reason"
    assert land_run.remeasure_stale_gap("measured-rev-drift: a.py", {}, tmp_path, tmp_path) == "measured-rev-drift: a.py"
    assert len(calls) == 2


def test_remeasure_stale_gap_returns_the_surviving_reason(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import measured_rev

    monkeypatch.setattr(measured_rev, "remeasure_reason", lambda run_dir, root: "measured-rev-drift: b.py")
    no_review = {"wave_not_run": [{"agent_type": land_run.TEST_LEG_AGENT_TYPE}]}
    assert land_run.remeasure_stale_gap("measured-rev-drift: a.py", no_review, tmp_path, tmp_path) == "measured-rev-drift: b.py"


def test_measured_rev_drift_uses_the_diagnosing_reads_sha(tmp_path, monkeypatch) -> None:
    import json

    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit import measured_rev as mr
    from coordinator_core.ops.dispatch_emit.ask_contract import MEASURED_REV_RECORD

    (tmp_path / ".git").mkdir()
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    recorded = commit._blob_sha1(b"x = 1\n")
    (run_dir / MEASURED_REV_RECORD).write_text(json.dumps({"blobs": {"a.py": recorded}, "removed": []}))
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: None)
    monkeypatch.setattr(mr, "_reread_bounded", lambda root, rel, deadline=None: None)
    monkeypatch.setattr(mr, "_diagnose_bounded", lambda *a, **k: commit.BlobDiagnosis(recorded, "late"))
    assert mr.measured_rev_drift(run_dir, tmp_path) == []
    monkeypatch.setattr(mr, "_diagnose_bounded", lambda *a, **k: commit.BlobDiagnosis("0" * 40, "late"))
    assert mr.measured_rev_drift(run_dir, tmp_path) == ["a.py"]


def _keep_list(repo, body):
    path = repo / ".coordinator-local" / "kept-runs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.mark.parametrize(("body", "other_goes"), [('{"runs": ["aaaa"]}', True), ("[1", False)])
def test_measured_export_of_a_keep_listed_run_stays(tmp_path, body, other_goes):
    from coordinator_core.ops.dispatch_emit import land_run as _lr

    (tmp_path / ".git").mkdir()
    for rid in ("ask-listed-aaaa", "ask-other-bbbb"):
        folder = tmp_path / "scratch" / "measured-rev" / rid
        folder.mkdir(parents=True)
        (folder / "f.txt").write_bytes(b"x")
    _keep_list(tmp_path, body)
    _lr._reap_measured_export(tmp_path, "ask-listed-aaaa")
    _lr._reap_measured_export(tmp_path, "ask-other-bbbb")
    assert (tmp_path / "scratch/measured-rev/ask-listed-aaaa/f.txt").read_bytes() == b"x"
    assert (tmp_path / "scratch/measured-rev/ask-other-bbbb").exists() is not other_goes
