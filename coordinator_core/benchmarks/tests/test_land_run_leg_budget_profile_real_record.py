"""`--real-record` replays a land_run up to the commit leg and commits nothing."""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_run_leg_budget_profile as prof
from coordinator_core.testing import git_setup
from coordinator_core.benchmarks import record_corpus
from coordinator_core.benchmarks.tests.test_land_run_halt_landing_20_files import _shared_under


pytestmark = [pytest.mark.complete]


@pytest.fixture(scope="module")
def _live_index_home(tmp_path_factory: pytest.TempPathFactory):
    """One shared-index folder for the module's live replays, so the live index is copied once."""
    with pytest.MonkeyPatch.context() as patch:
        _shared_under(patch, tmp_path_factory.mktemp("live-index"))
        yield


@pytest.fixture(autouse=True)
def _env_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("COORDINATOR_INVOCATION_ORIGIN", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, "x")


def test_stop_is_not_an_exception_subclass() -> None:
    assert issubclass(prof.StopBeforeCommit, BaseException)
    assert not issubclass(prof.StopBeforeCommit, Exception)


def test_real_record_params_drop_the_run_token_and_keep_the_recorded_halted_by(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    (tmp_path / "scratch" / "warp" / run_id).mkdir(parents=True)
    (tmp_path / "state" / "warp" / run_id).mkdir(parents=True)
    (tmp_path / "state" / "warp" / run_id / "manifest.json").write_text(json.dumps({"head_sha": "b" * 40}))
    (tmp_path / "scratch" / "warp" / run_id / "terminal-commit-params.json").write_text(json.dumps({
        "script_path": f"scratch/warp/{run_id}.workflow.mjs", "run_id": run_id, "run_token": "tok",
        "halted_by": {"halted": "commit"}, "doc_paths": ["docs/d.md"],
        "run_outcome": {"inline_review": {"prep": {"run_base_sha": None, "x": 1}}, "incomplete_chunks": [],
                        "landed_chunks": [], "ledger_verdict": {"items": []}},
    }))
    params = prof.real_record_params(tmp_path, run_id)
    assert "run_token" not in params
    assert params["halted_by"] == {"halted": "commit"}
    assert params["run_base_sha"] == "b" * 40
    assert params["inline_review"]["prep"] == {"run_base_sha": "b" * 40, "x": 1}
    assert params["doc_paths"] == ["docs/d.md"]


def _record_without_params(root: Path, run_id: str) -> None:
    state, scratch = root / "state" / "warp" / run_id, root / "scratch" / "warp" / run_id
    state.mkdir(parents=True)
    scratch.mkdir(parents=True)
    (state / "manifest.json").write_text(json.dumps({"head_sha": "9" * 40, "doc_writes": ["docs/delivery/d.md"]}))
    (state / "halted.json").write_text(json.dumps({
        "run_base_sha": "3" * 40, "run_artifacts": {"withheld": {"src/w.py": "halt-record-only"}},
    }))
    (state / "run-outcome.json").write_text(json.dumps({
        "inline_review": {"prep": {"run_base_sha": None, "x": 1}}, "incomplete_chunks": [],
        "landed_chunks": ["C9"], "ledger_verdict": {"items": []},
    }))
    (scratch / "run-base").write_text("5" * 40 + "\n")


def test_real_record_params_rebuild_a_run_with_no_terminal_commit_params(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    _record_without_params(tmp_path, run_id)
    params = prof.real_record_params(tmp_path, run_id)
    assert params["run_base_sha"] == "5" * 40
    assert params["inline_review"]["prep"] == {"run_base_sha": "5" * 40, "x": 1}
    assert params["script_path"] == f"scratch/warp/{run_id}.workflow.mjs"
    assert params["doc_paths"] == ["docs/delivery/d.md"]
    assert params["landed_chunks"] == ["C9"]
    assert "run_token" not in params


def test_run_base_falls_back_to_halted_then_manifest(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    _record_without_params(tmp_path, run_id)
    (tmp_path / "scratch" / "warp" / run_id / "run-base").unlink()
    assert prof.record_run_base(tmp_path, run_id) == "3" * 40
    (tmp_path / "state" / "warp" / run_id / "halted.json").unlink()
    assert prof.record_run_base(tmp_path, run_id) == "9" * 40


def test_a_run_with_neither_params_nor_outcome_is_refused(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    (tmp_path / "state" / "warp" / run_id).mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        prof.real_record_params(tmp_path, run_id)


def test_seed_copies_withheld_paths_the_live_tree_holds(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    src, dst = tmp_path / "src", tmp_path / "dst"
    _record_without_params(src, run_id)
    (src / "src").mkdir()
    (src / "src" / "w.py").write_text("dirty\n")
    dst.mkdir()
    prof.seed_real_record(src, dst, run_id)
    assert (dst / "src" / "w.py").read_text() == "dirty\n"


def test_seed_real_record_copies_the_record_and_script(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    src, dst = tmp_path / "src", tmp_path / "dst"
    for rel, text in (
        (f"state/warp/{run_id}/manifest.json", "{}"),
        (f"scratch/warp/{run_id}/terminal-commit-params.json", "{}"),
        (f"scratch/warp/{run_id}.workflow.mjs", "// s"),
    ):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    dst.mkdir()
    prof.seed_real_record(src, dst, run_id)
    assert (dst / f"state/warp/{run_id}/manifest.json").is_file()
    assert (dst / f"scratch/warp/{run_id}/terminal-commit-params.json").is_file()
    assert (dst / f"scratch/warp/{run_id}.workflow.mjs").read_text() == "// s"


def test_seed_real_record_copies_halt_withheld_index_and_sentinel(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    src, dst = tmp_path / "src", tmp_path / "dst"
    index = src / hwi.INDEX_DIR
    index.mkdir(parents=True)
    (index / "other-run.json").write_text("{}")
    (index / hwi.SENTINEL).write_text("")
    dst.mkdir()
    prof.seed_real_record(src, dst, "ask-20260101T000000-abcdef")
    assert (dst / hwi.INDEX_DIR / "other-run.json").is_file()
    assert (dst / hwi.INDEX_DIR / hwi.SENTINEL).is_file()


def _index_source(tmp_path: Path) -> Path:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    index = tmp_path / "src" / hwi.INDEX_DIR
    index.mkdir(parents=True)
    (index / "other-run.json").write_text("{}")
    return tmp_path / "src"


def _replay_seed(source: Path, root: Path, stack: ExitStack) -> None:
    root.mkdir()
    prof.seed_real_record(source, root, "ask-20260101T000000-abcdef", stack)


def test_a_second_replay_copies_no_index_file_and_drops_what_the_first_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    _shared_under(monkeypatch, tmp_path / "shared")
    source = _index_source(tmp_path)
    first, second = tmp_path / "one", tmp_path / "two"
    with ExitStack() as stack:
        _replay_seed(source, first, stack)
        (first / hwi.INDEX_DIR / "added.json").write_text("{}")
    assert not (first / hwi.INDEX_DIR).exists()
    before = record_corpus.copy_count()
    with ExitStack() as stack:
        _replay_seed(source, second, stack)
        assert sorted(p.name for p in (second / hwi.INDEX_DIR).iterdir()) == ["other-run.json"]
    assert record_corpus.copy_count() == before


@pytest.mark.parametrize("failures", [1, 2])
def test_a_vanishing_index_file_is_retried_once_then_copied_per_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, failures: int
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    _shared_under(monkeypatch, tmp_path / "shared")
    source = _index_source(tmp_path)
    real_copy = record_corpus._copy_file
    attempts: list = []

    def vanishing(src: Path, dst: Path) -> None:
        attempts.append(src)
        if len(attempts) <= failures:
            raise FileNotFoundError(src)
        real_copy(src, dst)

    monkeypatch.setattr(record_corpus, "_copy_file", vanishing)
    root = tmp_path / "case"
    with ExitStack() as stack:
        _replay_seed(source, root, stack)
        assert (root / hwi.INDEX_DIR / "other-run.json").is_file()
    err = capsys.readouterr().err
    assert len(attempts) == 2
    if failures == 1:
        assert "index fallback" not in err and not (root / hwi.INDEX_DIR).exists()
    else:
        assert "index fallback" in err and (root / hwi.INDEX_DIR / "other-run.json").is_file()


def _halted_record(clone: Path, run_id: str, status: str = "halted") -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    rec = clone / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "halted.json").write_text(json.dumps({"status": status}))
    (rec / "manifest.json").write_text("{}")
    (clone / hwi.INDEX_DIR).mkdir(parents=True, exist_ok=True)
    (clone / hwi.INDEX_DIR / f"{run_id}.json").write_text(json.dumps({"paths": ["a.py"], "at_ns": 1}))


def _fresh_id(tag: str) -> str:
    from datetime import datetime, timedelta, timezone

    return f"ask-{(datetime.now(timezone.utc) - timedelta(hours=1)).strftime('%Y%m%dT%H%M%S')}-{tag}"


def test_scale_halted_runs_copies_only_in_window_halted_runs_inside_the_clone(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    clone = tmp_path / "clone"
    live, old, landed = _fresh_id("aaaaaa"), "ask-20200101T000000-bbbbbb", _fresh_id("cccccc")
    _halted_record(clone, live)
    _halted_record(clone, old)
    _halted_record(clone, landed, status="landed")
    assert prof.in_window_halted_runs(clone) == [live]
    assert prof.scale_halted_runs(clone, 1) == 1
    assert not (clone / "state" / "warp" / f"{live}-x2").exists()
    assert prof.scale_halted_runs(clone, 3) == 3
    for k in (2, 3):
        assert (clone / "state" / "warp" / f"{live}-x{k}" / "halted.json").is_file()
        assert (clone / "state" / "warp" / f"{live}-x{k}" / "manifest.json").is_file()
        twin = json.loads((clone / hwi.INDEX_DIR / f"{live}-x{k}.json").read_text())
        assert twin["paths"] == ["a.py"] and twin["at_ns"] > 1
    assert not (clone / "state" / "warp" / f"{old}-x2").exists()
    assert not (clone / "state" / "warp" / f"{landed}-x2").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["clone"]


def test_script_locate_leg_is_listed_even_when_unreached() -> None:
    row = {r.attribution["leg"]: r for r in prof.leg_rows(prof.Profiler(attribute=False), 0.0, 0)}[prof.LEG_SCRIPT_LOCATE]
    assert row.axis == "leg:land_run.script_locate"
    assert row.attribution["not_reached"] is True and row.attribution["in_census"] is False
    assert row.attribution["bar_ms"] == prof.BAR_MS == 500.0 and row.attribution["over_bar"] is False


def test_script_locate_leg_flags_a_span_over_the_bar() -> None:
    p = prof.Profiler(attribute=False)
    p.marks = [(prof.LEG_SCRIPT_LOCATE, 0.0, 0, 0), (prof.LEG_SCRIPT_READ, 750.0, 1, 4)]
    by_leg = {r.attribution["leg"]: r for r in prof.leg_rows(p, 800.0, 1, 4)}
    locate = by_leg[prof.LEG_SCRIPT_LOCATE]
    assert (locate.process_time_ms, locate.spawns, locate.reads) == (750.0, 1, 4)
    assert locate.attribution["over_bar"] is True and locate.attribution["measured"] is True
    p.marks = [(prof.LEG_SCRIPT_LOCATE, 0.0, 0, 0), (prof.LEG_SCRIPT_READ, 499.0, 0, 0)]
    assert {r.attribution["leg"]: r for r in prof.leg_rows(p, 500.0, 0)}[prof.LEG_SCRIPT_LOCATE].attribution["over_bar"] is False


def test_attribute_adds_top_functions_to_the_script_locate_leg() -> None:
    p = prof.Profiler(attribute=True, per_leg=True)
    p.meter.start()
    try:
        p.mark(prof.LEG_SCRIPT_LOCATE)
        sum(i * i for i in range(20000))
        _ = json.dumps({"k": list(range(100))})
        p.mark(prof.LEG_SCRIPT_READ)
    finally:
        p._profile_off()
        p.meter.stop_ms()
    assert prof.LEG_AXIS_PREFIX + prof.LEG_SCRIPT_LOCATE in p.profiles
    locate = {r.attribution["leg"]: r for r in prof.leg_rows(p, p.tree_ms(), 0)}[prof.LEG_SCRIPT_LOCATE]
    assert locate.attribution["measured"] is True
    assert isinstance(locate.attribution["top_functions"], list)


def test_scale_below_one_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        prof.scale_halted_runs(tmp_path, 0)


def test_seed_real_record_without_an_index_copies_none(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi

    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    prof.seed_real_record(src, dst, "ask-20260101T000000-abcdef")
    assert not (dst / hwi.INDEX_DIR).exists()


def test_a_record_without_halted_by_replays_the_clean_path_from_its_top_level_params(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    (tmp_path / "scratch" / "warp" / run_id).mkdir(parents=True)
    (tmp_path / "state" / "warp" / run_id).mkdir(parents=True)
    (tmp_path / "state" / "warp" / run_id / "manifest.json").write_text(json.dumps({"head_sha": "b" * 40}))
    (tmp_path / "scratch" / "warp" / run_id / "terminal-commit-params.json").write_text(json.dumps({
        "script_path": "s.mjs", "inline_review": {"integration_stem": "stem"}, "incomplete_chunks": ["C2"],
    }))
    params = prof.real_record_params(tmp_path, run_id)
    assert "halted_by" not in params
    assert params["inline_review"]["integration_stem"] == "stem" and params["incomplete_chunks"] == ["C2"]


def test_both_commit_boundaries_stop_the_replay() -> None:
    assert prof.STOP_LEGS == {"land_run.commit", "land_run_halt._land.commit"}
    for leg in prof.STOP_LEGS:
        p = prof.Profiler(attribute=False, stop_before_commit=True)
        with pytest.raises(prof.StopBeforeCommit):
            p.mark(leg)
        assert p.commit_leg_reached is True
    p = prof.Profiler(attribute=False, stop_before_commit=True)
    p.mark("land_run_halt._land.integrity")
    assert p.commit_leg_reached is False


def test_leg_rows_carry_child_cpu_and_bytes_read() -> None:
    p = prof.Profiler(attribute=False)
    p.marks = [("a", 0.0, 0, 0), ("b", 900.0, 2, 3)]
    p.mark_extra = [(0.0, 100), (700.0, 1100)]
    by_leg = {r.attribution["leg"]: r for r in prof.leg_rows(p, 1000.0, 2, 3)}
    assert (by_leg["a"].process_time_ms, by_leg["a"].child_cpu_ms, by_leg["a"].bytes_read, by_leg["a"].spawns) == (900.0, 700.0, 1000, 2)


def test_the_detect_leg_is_listed_unreached_and_splits_its_pass_from_its_tail() -> None:
    p = prof.Profiler(attribute=False)
    row = {r.attribution["leg"]: r for r in prof.leg_rows(p, 0.0, 0)}[prof.LEG_DETECT]
    assert row.attribution["not_reached"] is True
    assert row.axis == "leg:authoring_leaks.import_closure.detect"
    p.marks = [(prof.LEG_DETECT, 0.0, 0, 0), ("next", 1000.0, 0, 0)]
    p.detect_calls = [{"process_time_ms": 250.0, "spawns": 0}, {"process_time_ms": 50.0, "spawns": 0}]
    row = {r.attribution["leg"]: r for r in prof.leg_rows(p, 1000.0, 0)}[prof.LEG_DETECT]
    assert (row.attribution["detect_calls"], row.attribution["detect_pass_ms"], row.attribution["detect_tail_ms"]) == (2, 300.0, 700.0)


def test_timed_detect_records_each_call_and_returns_its_result() -> None:
    p = prof.Profiler(attribute=False)
    wrapped = p.timed_detect(lambda x: x + 1)
    assert wrapped(1) == 2 and len(p.detect_calls) == 1


def test_seed_measured_blobs_writes_the_blobs_the_run_measured(tmp_path: Path) -> None:
    import subprocess

    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "init", "-q"], cwd=src, check=True, creationflags=flags)
    sha = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=src, input=b"measured\n", capture_output=True, check=True, creationflags=flags).stdout.decode().strip()
    run_id = "ask-20260101T000000-abcdef"
    record = src / "state" / "warp" / run_id
    record.mkdir(parents=True)
    (record / "measured-rev.json").write_text(json.dumps({"blobs": {"pkg/m.py": sha, "pkg/gone.py": "0" * 40, "../escape.py": sha}}))
    assert prof.seed_measured_blobs(src, dst, run_id) == 1
    assert (dst / "pkg" / "m.py").read_bytes() == b"measured\n"
    assert not (dst / "pkg" / "gone.py").exists() and not (tmp_path / "escape.py").exists()


def test_seed_measured_blobs_reads_every_blob_with_one_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["git", "init", "-q"], cwd=src, check=True, creationflags=flags)
    bodies = {"pkg/a.txt": b"one\n", "pkg/b.bin": b"\x00\n\ntwo\n\xff\n"}
    shas = {
        rel: subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=src, input=body, capture_output=True,
                            check=True, creationflags=flags).stdout.decode().strip()
        for rel, body in bodies.items()
    }
    tree = subprocess.run(["git", "write-tree"], cwd=src, capture_output=True, check=True,
                          creationflags=flags).stdout.decode().strip()
    run_id = "ask-20260101T000000-abcdef"
    record = src / "state" / "warp" / run_id
    record.mkdir(parents=True)
    measured = {"pkg/gone.py": "0" * 40, "pkg/tree": tree, "pkg/blank": "", **shas}
    (record / "measured-rev.json").write_text(json.dumps({"blobs": measured}))

    calls: list = []
    real_run = subprocess.run

    def counting_run(argv, **kwargs):
        calls.append(argv)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(prof.subprocess, "run", counting_run)
    assert prof.seed_measured_blobs(src, dst, run_id) == 2
    assert calls == [["git", "cat-file", "--batch"]]
    assert {rel: (dst / rel).read_bytes() for rel in bodies} == bodies
    assert sorted(p.name for p in (dst / "pkg").iterdir()) == ["a.txt", "b.bin"]

    calls.clear()
    (record / "measured-rev.json").write_text(json.dumps({"blobs": {"../escape.py": "0" * 40}}))
    assert prof.seed_measured_blobs(src, dst, run_id) == 0
    assert calls == []


def test_seed_bound_sizing_copies_the_run_sizing_from_the_pin_when_the_tree_lacks_it(tmp_path: Path) -> None:
    run_id = "ask-20260101T000000-abcdef"
    src, dst = tmp_path / "src", tmp_path / "dst"
    record = src / "state" / "warp" / run_id
    (record / "pinned" / "sizing").mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/2026-12/s.yaml"}))
    (record / "pinned" / "sizing" / "s.yaml").write_text("sz: 1\n")
    dst.mkdir()
    assert prof.seed_bound_sizing(src, dst, run_id) is True
    assert (dst / "state" / "sizings" / "2026-12" / "s.yaml").read_text() == "sz: 1\n"
    (record / "run.json").write_text(json.dumps({"sizing_rel": "../x.yaml"}))
    assert prof.seed_bound_sizing(src, dst, run_id) is False


HALTED_RUN = "warp-2026-12-18-2d4a51-2-unimatrix-codex-idle-wake-20261218T230727-81dbb7"
CLEAN_RUN = "warp-2026-12-18-2d4a51-3-guard-run-525ms-20261218T225730-fedd7d"
_RECORDED = all((prof._REPO / "scratch" / "warp" / run / "terminal-commit-params.json").is_file() for run in (HALTED_RUN, CLEAN_RUN))


@pytest.mark.skipif(not _RECORDED, reason="the recorded 81dbb7 and fedd7d runs are not in this tree")
def test_the_real_records_replay_down_the_halted_and_the_clean_land_paths(_live_index_home) -> None:
    halted = {r.attribution["leg"]: r for r in prof.run_real_record(HALTED_RUN, prof._REPO, False) if r.axis.startswith("leg:")}
    assert halted["land_run_halt._land.integrity"].attribution["measured"] is True
    detect = halted[prof.LEG_DETECT]
    assert detect.attribution["measured"] is True and {"detect_pass_ms", "detect_tail_ms"} <= set(detect.attribution)
    assert halted[prof.LEG_SCRIPT_READ].attribution["not_reached"] is True
    clean = {r.attribution["leg"]: r for r in prof.run_real_record(CLEAN_RUN, prof._REPO, False) if r.axis.startswith("leg:")}
    assert clean["land_run_halt._land.integrity"].attribution["not_reached"] is True
    assert clean[prof.LEG_SCRIPT_READ].attribution["measured"] is True and clean[prof.LEG_DETECT].attribution["measured"] is True


def test_the_census_reaches_the_halt_claims_and_detect_checks() -> None:
    census = prof.census_legs()
    assert "land_run_halt._land.claims" in census
    assert prof.LEG_DETECT in census


def test_the_foreign_scan_mark_is_a_listed_leg_row_with_a_500ms_bar() -> None:
    by_leg = {r.attribution["leg"]: r for r in prof.leg_rows(prof.Profiler(attribute=False), 0.0, 0)}
    row = by_leg[prof.LEG_FOREIGN_SCAN]
    assert row.axis == "leg:land_run.foreign_withheld_scan" and row.attribution["not_reached"] is True
    assert row.attribution["bar_ms"] == 500.0 and row.attribution["over_bar"] is False
    p = prof.Profiler(attribute=False)
    p.marks = [(prof.LEG_FOREIGN_SCAN, 0.0, 0, 0), ("next", 750.0, 0, 0)]
    assert {r.attribution["leg"]: r for r in prof.leg_rows(p, 800.0, 0)}[prof.LEG_FOREIGN_SCAN].attribution["over_bar"] is True


def test_every_leg_row_is_gated_at_500ms_the_excepted_retest_included() -> None:
    gate = "land_run._integrity.landing_test_gate"
    assert gate in prof.EXCEPTED_LEGS
    p = prof.Profiler(attribute=False)
    p.marks = [(gate, 0.0, 0, 0), ("a", 499.0, 0, 0), ("b", 1100.0, 0, 0)]
    rows = prof.leg_rows(p, 1200.0, 0)
    by_leg = {r.attribution["leg"]: r for r in rows}
    assert by_leg[gate].attribution["excepted"] is True and by_leg[gate].attribution["over_bar"] is False
    assert by_leg["a"].attribution["over_bar"] is True
    assert prof.over_bar_legs(rows) == ["leg:a"]
    p.marks[1] = ("a", 501.0, 0, 0)
    assert prof.over_bar_legs(prof.leg_rows(p, 1200.0, 0))[0] == "leg:" + gate


@pytest.mark.skipif(not _RECORDED, reason="the recorded 81dbb7 and fedd7d runs are not in this tree")
def test_the_clean_replay_gate_leg_own_time_is_under_the_bar_and_its_child_run_is_beside_it(_live_index_home) -> None:
    rows = prof.run_real_record(CLEAN_RUN, prof._REPO, False)
    gate = {r.attribution["leg"]: r for r in rows if r.axis.startswith("leg:")}["land_run._integrity.landing_test_gate"]
    assert gate.attribution["measured"] is True
    assert gate.attribution["own_process_time_ms"] < prof.PER_LEG_BAR_MS
    assert gate.attribution["child_cpu_ms"] == gate.child_cpu_ms
    assert gate.attribution["over_bar"] is False


def _gate_row(gate_ms: float, gate_child_ms: float):
    gate = "land_run._integrity.landing_test_gate"
    p = prof.Profiler(attribute=False)
    p.marks = [(gate, 0.0, 0, 0), ("other", gate_ms, 0, 0)]
    p.mark_extra = [(0.0, 0), (gate_child_ms, 0)]
    return {r.attribution["leg"]: r for r in prof.leg_rows(p, gate_ms + 1.0, 0)}[gate]


def test_the_gate_leg_row_splits_own_and_child_time_and_over_bar_reads_own_time() -> None:
    row = _gate_row(900.0, 700.0)
    assert row.process_time_ms == 900.0 and row.child_cpu_ms == 700.0
    assert row.attribution["own_process_time_ms"] == 200.0 and row.attribution["child_cpu_ms"] == 700.0
    assert row.attribution["over_bar"] is False
    row = _gate_row(900.0, 300.0)
    assert row.attribution["own_process_time_ms"] == 600.0 and row.attribution["over_bar"] is True


def test_a_leg_outside_the_excepted_set_reads_own_plus_child_time_for_over_bar() -> None:
    p = prof.Profiler(attribute=False)
    p.marks = [("land_run.x", 0.0, 0, 0), ("land_run.y", 600.0, 0, 0)]
    p.mark_extra = [(0.0, 0), (450.0, 0)]
    row = {r.attribution["leg"]: r for r in prof.leg_rows(p, 700.0, 0)}["land_run.x"]
    assert row.attribution["own_process_time_ms"] == 150.0 and row.attribution["over_bar"] is True


def _stub_replay(monkeypatch: pytest.MonkeyPatch, leg_ms: float) -> dict:
    seen: dict = {}

    def fake(run_id, source_root, attribute, halted_scale=1, seed_verdicts=True, live_siblings=0):
        seen.update(run_id=run_id, live_siblings=live_siblings)
        p = prof.Profiler(attribute=False)
        p.marks = [("land_run.x", 0.0, 0, 0), ("land_run.y", leg_ms, 0, 0)]
        return [prof.AxisRow(prof.WHOLE_OP, 10.0, 0, 0, {"outcome": "ok"})] + prof.leg_rows(p, leg_ms, 0)

    monkeypatch.setattr(prof, "run_real_record", fake)
    return seen


def test_real_record_and_live_siblings_combine_and_the_exit_gates_the_500ms_bar(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    seen = _stub_replay(monkeypatch, 450.0)
    assert prof.main(["--real-record", HALTED_RUN, "--live-siblings", "6", "--json"]) == 0
    assert seen == {"run_id": HALTED_RUN, "live_siblings": 6}
    seen = _stub_replay(monkeypatch, 550.0)
    assert prof.main(["--real-record", CLEAN_RUN, "--live-siblings", "6", "--json"]) == 1
    assert "OVER-BAR: leg:land_run.x" in capsys.readouterr().err


@pytest.mark.skipif(not _RECORDED, reason="the recorded 81dbb7 and fedd7d runs are not in this tree")
def test_the_real_record_replays_under_live_siblings_and_lists_every_leg(_live_index_home) -> None:
    rows = prof.run_real_record(HALTED_RUN, prof._REPO, False, live_siblings=2)
    legs = {r.attribution["leg"]: r for r in rows if r.axis.startswith("leg:")}
    assert legs["land_run_halt._land.claims"].attribution["measured"] is True
    assert prof.LEG_FOREIGN_SCAN in legs and "over_bar" in legs[prof.LEG_DETECT].attribution
    assert set(rows[0].attribution["live_sibling_outcomes"]) == {"s0", "s1"}
