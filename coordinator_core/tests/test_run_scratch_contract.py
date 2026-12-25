"""Contract test for coordinator_core.run_scratch; vendoring repos copy it with the module (docs/reference/run-scratch-contract.md)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core import owner_mark, run_scratch

_REPO_ROOT = Path(__file__).resolve().parents[2]

DEAD_PID = 2_000_000_000
NAME_RE = re.compile(r"^.+\.\d{8}T\d{6}Z\.\d+$")


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    scratch, build = tmp_path / "scratch", tmp_path / "build"
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(scratch))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(build))
    return {"scratch": scratch, "build": build}


@pytest.fixture
def vendored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The module as a vendored copy sees the box: no machine_resolver, a registry dir of TOML files."""
    registry = tmp_path / "machine-local"
    registry.mkdir()
    monkeypatch.setattr(run_scratch, "_machine_resolver", lambda: None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for key in ("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", "MACHINE_LOCAL_PATHS_BUILD_ROOT"):
        monkeypatch.delenv(key, raising=False)
    return registry


def _dead_claim(kind_dir: Path, slug: str, stamp: str, complete: bool = False) -> Path:
    path = kind_dir / f"{slug}.{stamp}.{DEAD_PID}"
    path.mkdir(parents=True)
    (path / "payload.txt").write_text("x", encoding="utf-8")
    mark = {"pid": DEAD_PID, "procStart": None, "startedAt": stamp, "complete": complete, "root": "build"}
    (path / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    return path


def test_env_wins_over_registry_and_names_both_roots(roots, tmp_path: Path) -> None:
    assert run_scratch.scratch_root() == roots["scratch"]
    assert run_scratch.build_root() == roots["build"]


@pytest.mark.parametrize("value", ["/mnt/box/scratch", "\\\\fileserver\\share\\scratch", "relative\\scratch", "relative/scratch"])
def test_registry_values_of_every_os_path_shape_round_trip(vendored: Path, value: str) -> None:
    (vendored / "registry.toml").write_text('[paths]\nscratch_root = ' + json.dumps(value) + "\n", encoding="utf-8")
    assert run_scratch.scratch_root() == Path(value)


def test_local_registry_beats_registry_and_flat_keys_read(vendored: Path) -> None:
    (vendored / "registry.toml").write_text('"paths.scratch_root" = "/base/s"\n[paths]\nbuild_root = "/base/b"\n', encoding="utf-8")
    assert run_scratch.scratch_root() == Path("/base/s")
    assert run_scratch.build_root() == Path("/base/b")
    (vendored / "registry.local.toml").write_text('[paths]\nscratch_root = "/local/s"\n', encoding="utf-8")
    assert run_scratch.scratch_root() == Path("/local/s")
    assert run_scratch.build_root() == Path("/base/b")


def test_env_beats_registry_files_in_the_vendored_path(vendored: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (vendored / "registry.toml").write_text('[paths]\nscratch_root = "/base/s"\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", "/env/s")
    assert run_scratch.scratch_root() == Path("/env/s")


def test_empty_registry_value_reads_unset(vendored: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (vendored / "registry.toml").write_text('[paths]\nscratch_root = ""\n', encoding="utf-8")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    assert run_scratch.scratch_root() == tmp_path / "tmp" / "coordinator"


def test_unset_build_falls_back_to_scratch_and_unset_scratch_to_tempdir(vendored: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    assert run_scratch.scratch_root() == tmp_path / "tmp" / "coordinator"
    assert run_scratch.build_root() == tmp_path / "tmp" / "coordinator"
    (vendored / "registry.toml").write_text('[paths]\nscratch_root = "/only/s"\n', encoding="utf-8")
    assert run_scratch.build_root() == Path("/only/s")


def test_claim_creates_named_dir_with_owner_mark(roots) -> None:
    path = run_scratch.claim("repo", "clones", "slug.v1")
    assert path.parent == roots["scratch"] / "repo" / "clones"
    assert NAME_RE.match(path.name) and path.name.endswith(f".{os.getpid()}") and path.name.startswith("slug.v1.")
    mark = json.loads((path / ".owner.json").read_text(encoding="utf-8"))
    assert mark["pid"] == os.getpid() and mark["complete"] is False
    assert mark["procStart"] == run_scratch.proc_start(os.getpid())
    assert mark["startedAt"]


def test_holder_mark_ok_true_for_own_claim_false_for_missing_and_foreign(roots, tmp_path: Path) -> None:
    path = run_scratch.claim("repo", "k", "s")
    assert run_scratch.holder_mark_ok(path) == (True, "")
    mark = json.loads((path / ".owner.json").read_text(encoding="utf-8"))
    mark["procStart"] = "someone-else"
    (path / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    assert run_scratch.holder_mark_ok(path) == (False, "foreign")
    (path / ".owner.json").unlink()
    assert run_scratch.holder_mark_ok(path) == (False, "foreign")
    shutil.rmtree(path)
    assert run_scratch.holder_mark_ok(path) == (False, "missing")
    assert not path.exists()


def test_holder_mark_ok_refuses_another_pid(roots) -> None:
    path = run_scratch.claim("repo", "k", "s", pid=DEAD_PID)
    assert run_scratch.holder_mark_ok(path) == (False, "foreign")


def test_claim_finish_and_sweep_append_bounded_identity_records(roots, tmp_path: Path) -> None:
    log = tmp_path / "records" / "identity.jsonl"
    record = run_scratch.identity_recorder(log)
    kind_dir = roots["build"] / "repo" / "k"
    dead = _dead_claim(kind_dir, "old", "20200101T000000Z")
    path = run_scratch.claim("repo", "k", "s", root="build", record=record)
    assert not dead.exists()
    run_scratch.finish(path, record=record)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r["action"] for r in rows] == ["sweep", "claim", "finish"]
    for row in rows:
        assert row["pid"] == os.getpid() and row["procStart"] == run_scratch.proc_start(os.getpid())
        assert row["path"] and row["at"]


def test_identity_log_keeps_only_the_newest_lines(tmp_path: Path) -> None:
    log = tmp_path / "identity.jsonl"
    for n in range(7):
        run_scratch.append_identity(log, {"n": n}, cap=3)
    assert [json.loads(x)["n"] for x in log.read_text(encoding="utf-8").splitlines()] == [4, 5, 6]


def test_claim_mark_is_readable_by_owner_mark(roots) -> None:
    path = run_scratch.claim("repo", "clones", "s")
    mark = owner_mark.read_mark(path)
    assert mark is not None and mark["owner_kind"] == "pid" and mark["owner_id"] == str(os.getpid())


def test_two_claims_in_one_second_get_distinct_dirs(roots) -> None:
    first = run_scratch.claim("repo", "k", "s")
    second = run_scratch.claim("repo", "k", "s")
    assert first != second and first.exists() and second.exists()


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "c:x"])
def test_claim_refuses_a_non_segment_name(roots, bad: str) -> None:
    for args in ((bad, "k", "s"), ("r", bad, "s"), ("r", "k", bad)):
        with pytest.raises(ValueError):
            run_scratch.claim(*args)


def test_claim_rejects_an_unknown_root(roots) -> None:
    with pytest.raises(ValueError):
        run_scratch.claim("r", "k", "s", root="elsewhere")


def test_finish_deletes_a_scratch_claim(roots) -> None:
    path = run_scratch.claim("repo", "k", "s")
    (path / "sub").mkdir()
    (path / "sub" / "f.txt").write_text("x", encoding="utf-8")
    result = run_scratch.finish(path)
    assert not path.exists() and result["action"] == "deleted"


def test_finish_refuses_a_path_that_is_not_a_claim(roots, tmp_path: Path) -> None:
    victim = tmp_path / "keepme"
    victim.mkdir()
    with pytest.raises(ValueError):
        run_scratch.finish(victim)
    assert victim.exists()


def test_three_successive_builds_leave_the_latest_and_previous(roots) -> None:
    claims = []
    for _ in range(3):
        path = run_scratch.claim("repo", "clone", "b", root="build")
        (path / "out.bin").write_text("x", encoding="utf-8")
        run_scratch.finish(path)
        claims.append(path)
    kind_dir = roots["build"] / "repo" / "clone"
    assert sorted(p.name for p in kind_dir.iterdir()) == sorted(c.name for c in claims[1:])
    assert not claims[0].exists()


def test_retention_key_is_repo_and_kind(roots) -> None:
    for kind in ("a", "b"):
        for _ in range(3):
            run_scratch.finish(run_scratch.claim("repo", kind, "s", root="build"))
    for kind in ("a", "b"):
        assert len(list((roots["build"] / "repo" / kind).iterdir())) == 2


def test_a_keep_if_held_oldest_entry_survives_finish_and_is_not_counted(roots) -> None:
    held = run_scratch.claim("repo", "k", "s", root="build")
    run_scratch.finish(held, keep_if=lambda p: p == held)
    later = [run_scratch.claim("repo", "k", "s", root="build") for _ in range(3)]
    for path in later:
        run_scratch.finish(path, keep_if=lambda p: p == held)
    assert held.exists() and not later[0].exists() and later[1].exists() and later[2].exists()


def test_sweep_keep_if_spares_a_dead_claim_and_a_raising_keep_if_holds(roots) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    dead = _dead_claim(kind_dir, "s", "20200101T000000Z")
    other = _dead_claim(kind_dir, "s", "20200102T000000Z")

    def boom(_p):
        raise RuntimeError("lease unreadable")

    assert run_scratch.sweep(roots["scratch"], keep_if=lambda p: p == dead) == [str(other)]
    assert dead.exists()
    assert run_scratch.sweep(roots["scratch"], keep_if=boom) == [] and dead.exists()
    assert run_scratch.sweep(roots["scratch"]) == [str(dead)]


def test_read_mark_and_sweep_kind_are_public(roots) -> None:
    path = run_scratch.claim("repo", "k", "s")
    assert run_scratch.read_mark(path)["pid"] == os.getpid()
    assert run_scratch.read_mark(path.parent) is None
    dead = _dead_claim(path.parent, "s", "20200101T000000Z")
    assert run_scratch.sweep_kind(path.parent) == [str(dead)] and path.exists()


@pytest.mark.parametrize("folder,swept", [("coordinator_core", False), ("tools", True)])
def test_without_the_keep_list_reader_only_a_vendored_copy_sweeps(roots, monkeypatch, folder: str, swept: bool) -> None:
    path = run_scratch.claim("repo", "k", "s")
    dead = _dead_claim(path.parent, "s", "20200101T000000Z")
    monkeypatch.setattr(run_scratch, "__file__", str(Path("repo") / folder / "run_scratch.py"))
    monkeypatch.delattr("coordinator_core.ops.kept_runs", raising=False)
    monkeypatch.setitem(sys.modules, "coordinator_core.ops.kept_runs", None)
    assert run_scratch.sweep_kind(path.parent) == ([str(dead)] if swept else [])
    assert dead.exists() is not swept


def test_a_claim_sweep_of_a_crowded_kind_dir_is_fast_and_spawn_free(roots, monkeypatch: pytest.MonkeyPatch) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    for n in range(40):
        _dead_claim(kind_dir, "s", f"2020{n // 28 + 1:02d}{n % 28 + 1:02d}T000000Z")

    def boom(*_a, **_k):
        raise AssertionError("spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", boom)
    started = time.perf_counter()
    run_scratch.claim("repo", "k", "new")
    assert time.perf_counter() - started < 0.5
    assert sum(1 for p in kind_dir.iterdir() if p.name.endswith(f".{DEAD_PID}")) == 40 - run_scratch.CLAIM_SWEEP_CAP


def test_an_incomplete_live_build_does_not_count_against_keep(roots) -> None:
    running = run_scratch.claim("repo", "k", "s", root="build")
    done = [run_scratch.claim("repo", "k", "s", root="build") for _ in range(2)]
    for path in done:
        run_scratch.finish(path)
    assert running.exists() and all(p.exists() for p in done)


def test_sweep_removes_a_dead_pid_claim_and_keeps_a_live_one(roots) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    live = run_scratch.claim("repo", "k", "live")
    dead = _dead_claim(kind_dir, "s", "20200101T000000Z")
    removed = run_scratch.sweep(roots["scratch"])
    assert not dead.exists() and live.exists() and str(dead) in removed


def test_a_complete_claim_with_a_dead_owner_is_kept_within_keep(roots) -> None:
    kind_dir = roots["build"] / "repo" / "k"
    older = _dead_claim(kind_dir, "s", "20200101T000000Z", complete=True)
    newer = _dead_claim(kind_dir, "s", "20200102T000000Z", complete=True)
    oldest = _dead_claim(kind_dir, "s", "20190101T000000Z", complete=True)
    run_scratch.sweep(roots["build"])
    assert older.exists() and newer.exists() and not oldest.exists()


def test_sweep_keep_argument_is_honoured(roots) -> None:
    kind_dir = roots["build"] / "repo" / "k"
    claims = [_dead_claim(kind_dir, "s", f"2020010{n}T000000Z", complete=True) for n in range(1, 4)]
    run_scratch.sweep(roots["build"], keep=1)
    assert [c.exists() for c in claims] == [False, False, True]


def test_procstart_mismatch_on_a_live_pid_is_dead_but_null_is_judged_on_liveness(roots) -> None:
    if run_scratch.proc_start(os.getpid()) is None:
        pytest.skip("procStart unreadable on this platform")
    kind_dir = roots["scratch"] / "repo" / "k"
    reused = run_scratch.claim("repo", "k", "reused")
    mark = json.loads((reused / ".owner.json").read_text(encoding="utf-8"))
    mark["procStart"] = "not-this-process"
    (reused / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    unreadable = run_scratch.claim("repo", "k", "unreadable")
    mark = json.loads((unreadable / ".owner.json").read_text(encoding="utf-8"))
    mark["procStart"] = None
    (unreadable / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    honest = run_scratch.claim("repo", "k", "honest")
    run_scratch.sweep(roots["scratch"])
    assert not reused.exists() and unreadable.exists() and honest.exists() and kind_dir.exists()


def test_markless_claim_named_dir_is_swept_after_24h_only(roots) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    old, young = kind_dir / "s.20200101T000000Z.1", kind_dir / "s.20200102T000000Z.1"
    for path in (old, young):
        path.mkdir(parents=True)
    stale = time.time() - 25 * 3600
    os.utime(old, (stale, stale))
    run_scratch.sweep(roots["scratch"])
    assert not old.exists() and young.exists()


def test_children_that_are_not_claim_shaped_are_never_swept(roots) -> None:
    repo_dir = roots["build"] / "repo"
    output = repo_dir / "output"
    output.mkdir(parents=True)
    stale = time.time() - 90 * 86400
    keep = [output / "artifact", repo_dir / "loose-dir", roots["build"] / "top-level"]
    for path in keep:
        path.mkdir(parents=True, exist_ok=True)
        os.utime(path, (stale, stale))
    run_scratch.sweep(roots["build"])
    assert all(p.exists() for p in keep)


def test_a_claim_bounds_its_own_sweep(roots) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    dead = [_dead_claim(kind_dir, "s", f"2020{n:04d}T000000Z") for n in range(101, 113)]
    run_scratch.claim("repo", "k", "new")
    assert sum(not p.exists() for p in dead) == run_scratch.CLAIM_SWEEP_CAP


def test_sweep_cap_argument_bounds_removals(roots) -> None:
    kind_dir = roots["scratch"] / "repo" / "k"
    for n in range(5):
        _dead_claim(kind_dir, "s", f"2020010{n}T000000Z")
    assert len(run_scratch.sweep(roots["scratch"], cap=2)) == 2


def test_a_locked_file_never_raises_and_the_next_sweep_retries(roots, monkeypatch: pytest.MonkeyPatch) -> None:
    path = run_scratch.claim("repo", "k", "s")
    real = shutil.rmtree

    def locked(*_a, **_k):
        raise PermissionError("held open")

    monkeypatch.setattr(shutil, "rmtree", locked)
    result = run_scratch.finish(path)
    assert result["removed"] == [] and path.exists()
    assert run_scratch.sweep(roots["scratch"]) == []
    monkeypatch.setattr(shutil, "rmtree", real)
    assert run_scratch.sweep(roots["scratch"]) == [str(path)]
    assert not path.exists()


def test_a_readonly_file_is_cleared_and_deleted(roots) -> None:
    path = run_scratch.claim("repo", "k", "s")
    locked = path / "ro.txt"
    locked.write_text("x", encoding="utf-8")
    os.chmod(locked, 0o444)
    run_scratch.finish(path)
    assert not path.exists()


def test_claim_finish_sweep_spawn_nothing(roots, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "system", boom)
    _dead_claim(roots["scratch"] / "repo" / "k", "s", "20200101T000000Z")
    run_scratch.finish(run_scratch.claim("repo", "k", "s"))
    run_scratch.finish(run_scratch.claim("repo", "k", "b", root="build"))
    run_scratch.sweep(roots["scratch"])
    run_scratch.sweep(roots["build"])


def test_proc_start_is_stable_for_this_process_and_none_for_a_dead_pid() -> None:
    first = run_scratch.proc_start(os.getpid())
    assert first is None or (isinstance(first, str) and first == run_scratch.proc_start(os.getpid()))
    assert run_scratch.proc_start(DEAD_PID) is None
    assert run_scratch.proc_start(0) is None and run_scratch.proc_start("x") is None


def test_linux_procstart_is_field_22_even_when_comm_has_parens_and_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    line = "123 (we ) ird (name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 424242 99 100\n"
    import io

    monkeypatch.setattr(run_scratch, "open", lambda *_a, **_k: io.StringIO(line), raising=False)
    monkeypatch.setattr(os, "sysconf", lambda _name: 100, raising=False)
    assert run_scratch._proc_start_linux(123) == str(424242 * 10**9 // 100)


def _live_claim_with_scheme(roots, scheme) -> Path:
    path = run_scratch.claim("repo", "k", "s")
    mark = json.loads((path / ".owner.json").read_text(encoding="utf-8"))
    if scheme is None:
        mark.pop("procStartScheme")
    else:
        mark["procStartScheme"] = scheme
    mark["procStart"] = "token-on-another-clock"
    (path / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    return path


def _other_scheme() -> str:
    return next(s for s in run_scratch.SCHEMES if s != run_scratch.proc_start_scheme())


def test_claim_mark_and_identity_carry_the_scheme(roots) -> None:
    assert run_scratch.proc_start_scheme() in run_scratch.SCHEMES
    path = run_scratch.claim("repo", "k", "s")
    assert json.loads((path / ".owner.json").read_text(encoding="utf-8"))["procStartScheme"] == run_scratch.proc_start_scheme()
    rec = run_scratch.identity("claim", path)
    assert {"runId", "pid", "procStart", "procStartScheme", "site"} <= set(rec)
    assert rec["procStartScheme"] == run_scratch.proc_start_scheme()
    rec = run_scratch.identity("claim", path, run_id="r1", site="here")
    assert rec["runId"] == "r1" and rec["site"] == "here"


def test_recorder_injects_run_id_and_site_and_defaults_site_to_the_action(roots, tmp_path: Path) -> None:
    log = tmp_path / "id.jsonl"
    path = run_scratch.claim("repo", "k", "s", record=run_scratch.identity_recorder(log, run_id="r9", site="caller"))
    run_scratch.finish(path, record=run_scratch.identity_recorder(log))
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["runId"] == "r9" and rows[0]["site"] == "caller"
    assert rows[1]["site"] == "finish" and rows[1]["runId"] == ""


def test_foreign_scheme_live_pid_is_held_and_never_swept(roots) -> None:
    path = _live_claim_with_scheme(roots, _other_scheme())
    mark = run_scratch.read_mark(path)
    assert run_scratch.owner_verdict(mark) == "held" and run_scratch.owner_alive(mark)
    assert run_scratch.sweep(roots["scratch"]) == []
    assert path.exists()


@pytest.mark.parametrize("scheme", [None, "bogus-scheme"])
def test_unknown_or_absent_scheme_live_pid_is_held(roots, scheme) -> None:
    path = _live_claim_with_scheme(roots, scheme)
    assert run_scratch.owner_verdict(run_scratch.read_mark(path)) == "held"
    assert run_scratch.sweep(roots["scratch"]) == []
    assert path.exists()


def test_same_scheme_mismatched_token_is_dead_and_dead_pid_is_dead(roots) -> None:
    if run_scratch.proc_start(os.getpid()) is None:
        pytest.skip("procStart unreadable on this platform")
    path = _live_claim_with_scheme(roots, run_scratch.proc_start_scheme())
    assert run_scratch.owner_verdict(run_scratch.read_mark(path)) == "dead"
    assert run_scratch.sweep(roots["scratch"]) == [str(path)]
    assert run_scratch.owner_verdict({"pid": DEAD_PID, "procStartScheme": "bogus"}) == "dead"


def test_holder_mark_ok_requires_a_matching_scheme(roots) -> None:
    path = run_scratch.claim("repo", "k", "s")
    assert run_scratch.holder_mark_ok(path) == (True, "")
    mark = run_scratch.read_mark(path)
    mark["procStartScheme"] = _other_scheme()
    (path / ".owner.json").write_text(json.dumps(mark), encoding="utf-8")
    assert run_scratch.holder_mark_ok(path) == (False, "foreign")


def test_build_pin_env_wins_over_resolver_and_scratch_pin_feeds_the_build_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resolver:
        def registry_get(self, key: str):
            return "/registry/" + key

    monkeypatch.setattr(run_scratch, "_machine_resolver", lambda: _Resolver())
    monkeypatch.delenv(run_scratch.BUILD_PIN_ENV, raising=False)
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, "/pin/s")
    assert run_scratch.scratch_root() == Path("/pin/s")
    assert run_scratch.build_root() == Path("/registry/paths.build_root")
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, "/pin/b")
    assert run_scratch.build_root() == Path("/pin/b")
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV)
    assert run_scratch.scratch_root() == Path("/registry/paths.scratch_root")


def test_pid_alive_reads_true_for_self_and_false_for_nonsense() -> None:
    assert run_scratch.pid_alive(os.getpid())
    assert not run_scratch.pid_alive(DEAD_PID) and not run_scratch.pid_alive(0) and not run_scratch.pid_alive("x")


def _cli(capsys, *argv: str) -> tuple[int, dict]:
    code = run_scratch.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_cli_root_prints_both_roots(roots, capsys) -> None:
    code, out = _cli(capsys, "root")
    assert code == 0 and out == {"scratch": str(roots["scratch"]), "build": str(roots["build"])}


def test_cli_claim_finish_sweep_round_trip(roots, capsys) -> None:
    code, out = _cli(capsys, "claim", "repo", "k", "s", "--pid", str(os.getpid()))
    path = Path(out["path"])
    assert code == 0 and path.is_dir() and path.parent == roots["scratch"] / "repo" / "k"
    _dead_claim(roots["scratch"] / "repo" / "k", "s", "20200101T000000Z")
    code, swept = _cli(capsys, "sweep", "--root", "scratch")
    assert code == 0 and len(swept["removed"]) == 1 and path.exists()
    code, done = _cli(capsys, "finish", str(path))
    assert code == 0 and done["action"] == "deleted" and not path.exists()


def test_cli_build_claim_finish_keeps_two(roots, capsys) -> None:
    for _ in range(3):
        _, out = _cli(capsys, "claim", "repo", "k", "s", "--root", "build", "--pid", str(os.getpid()))
        _cli(capsys, "finish", out["path"])
    assert len(list((roots["build"] / "repo" / "k").iterdir())) == 2


def test_cli_reports_an_error_as_json_with_exit_2(roots, capsys) -> None:
    code, out = _cli(capsys, "claim", "a/b", "k", "s")
    assert code == 2 and "error" in out


@pytest.mark.spawns_process
def test_module_entry_prints_json_naming_both_roots(roots) -> None:
    env = dict(os.environ, MACHINE_LOCAL_PATHS_SCRATCH_ROOT=str(roots["scratch"]), MACHINE_LOCAL_PATHS_BUILD_ROOT=str(roots["build"]))
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.run_scratch", "root"],
        cwd=_REPO_ROOT, capture_output=True, text=True, env=env, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(proc.stdout) == {"scratch": str(roots["scratch"]), "build": str(roots["build"])}


def test_env_pin_beats_a_resolver_registry_value(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resolver:
        def registry_get(self, key: str):
            return "/registry/" + key

    monkeypatch.setattr(run_scratch, "_machine_resolver", lambda: _Resolver())
    monkeypatch.delenv(run_scratch.root_env_name(run_scratch.SCRATCH), raising=False)
    assert run_scratch.scratch_root() == Path("/registry/paths.scratch_root")
    monkeypatch.setenv(run_scratch.root_env_name(run_scratch.SCRATCH), "/pinned/s")
    assert run_scratch.scratch_root() == Path("/pinned/s")


def test_a_swept_box_is_logged_before_removal(roots, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    dead = _dead_claim(roots["scratch"] / "repo" / "k", "s", "20200101T000000Z")
    log = tmp_path / "settings" / "logs" / "deletions.jsonl"
    real, seen = run_scratch._remove, []

    def spy(path):
        seen.append(log.read_text(encoding="utf-8"))
        return real(path)

    monkeypatch.setattr(run_scratch, "_remove", spy)
    assert run_scratch.sweep_boxes() == [str(dead)]
    assert dead.name in seen[0]


def test_a_test_resolves_machine_local_roots_despite_the_session_pin(roots) -> None:
    assert run_scratch.SCRATCH_PIN_ENV not in os.environ
    assert run_scratch.BUILD_PIN_ENV not in os.environ
    assert run_scratch.scratch_root() == roots["scratch"]
    assert run_scratch.build_root() == roots["build"]


def _registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    folder = tmp_path / "registry"
    folder.mkdir()
    (folder / "registry.local.toml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(folder))


def _folder_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("form", ["{path}", "{path}/*"])
@pytest.mark.parametrize("level", ["repo", "kind", "entry", "inside"])
def test_sweep_keeps_what_a_protected_folder_covers(roots, tmp_path, monkeypatch, form: str, level: str) -> None:
    kept = _dead_claim(roots["build"] / "game" / "k", "s", "20200101T000000Z")
    other = _dead_claim(roots["build"] / "repo" / "k", "s", "20200101T000000Z")
    listed = {"repo": kept.parent.parent, "kind": kept.parent, "entry": kept, "inside": kept / "sub"}[level]
    _registry(tmp_path, monkeypatch, f"[paths]\nprotected_roots = [{json.dumps(form.format(path=listed.as_posix()))}]\n")
    assert run_scratch.sweep(roots["build"]) == [str(other)]
    assert (kept / "payload.txt").read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("text", ["[paths\n", '[paths]\nprotected_roots = "D:/one"\n', "[paths]\nprotected_roots = [1]\n"])
def test_sweep_deletes_nothing_when_the_protected_list_cannot_be_read(roots, tmp_path, monkeypatch, text: str) -> None:
    dead = _dead_claim(roots["build"] / "repo" / "k", "s", "20200101T000000Z")
    _registry(tmp_path, monkeypatch, text)
    assert run_scratch.sweep(roots["build"]) == [] and dead.exists()


@pytest.mark.parametrize("level", ["repo", "kind", "entry"])
def test_sweep_does_not_follow_a_folder_link(roots, tmp_path, level: str) -> None:
    outside = tmp_path / "outside"
    dead = _dead_claim(outside / "k", "s", "20200101T000000Z")
    link, target = {
        "repo": (roots["build"] / "repo", outside),
        "kind": (roots["build"] / "repo" / "k", outside / "k"),
        "entry": (roots["build"] / "repo" / "k" / dead.name, dead),
    }[level]
    _folder_link(link, target)
    assert run_scratch.sweep(roots["build"]) == []
    assert (dead / "payload.txt").exists() and link.exists()


def test_a_link_inside_a_dead_claim_goes_without_its_target(roots, tmp_path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("keep", encoding="utf-8")
    dead = _dead_claim(roots["build"] / "repo" / "k", "s", "20200101T000000Z")
    _folder_link(dead / "in", outside)
    assert run_scratch.sweep(roots["build"]) == [str(dead)]
    assert (outside / "file.txt").read_text(encoding="utf-8") == "keep"
