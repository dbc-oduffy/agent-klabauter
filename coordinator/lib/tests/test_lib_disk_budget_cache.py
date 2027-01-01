"""Falsifier tests for the cache pruner (disk_budget.prune_cache) and Policy/roots.

uv is stubbed through the injected runner; fixture trees live under tmp_path only.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import disk_budget  # noqa: E402
import disk_budget_cache  # noqa: E402
from disk_budget import GiB, Policy, resolve_roots  # noqa: E402

MiB = 1024 * 1024


def _file(path: Path, size: int, mtime: float = 1_700_000_000.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)
    os.utime(path, (mtime, mtime))
    # trap: a dir's own mtime counts towards its age; left at "now", dirs tie on a coarse clock and sort by name.
    os.utime(path.parent, (mtime, mtime))
    return path


class FakeUv:
    """Runner stub: `prune` frees `prune_frees` bytes, `clean` empties the cache."""

    def __init__(self, uv_dir: Path, prune_frees: int = 0):
        self.uv_dir = uv_dir
        self.prune_frees = prune_frees
        self.calls = []

    def __call__(self, argv, timeout_s):
        self.calls.append(tuple(argv))
        sub = argv[-1]
        blobs = sorted(self.uv_dir.rglob("blob*"))
        if sub == "clean":
            for b in blobs:
                b.unlink()
        elif sub == "prune" and self.prune_frees:
            freed = 0
            for b in blobs:
                if freed >= self.prune_frees:
                    break
                freed += b.stat().st_size
                b.unlink()
        return 0


@pytest.fixture(autouse=True)
def _isolated_registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_DISK_BUDGET_CAPS", raising=False)
    return registry


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def _pressed(_path):
    return 1 * MiB


def _roomy(_path):
    return 500 * 1024 * MiB


def _prune(roots, runner, free_probe=_pressed, **policy):
    return disk_budget.prune_cache(
        Policy(**policy), time.monotonic() + 30, roots=roots, runner=runner, free_probe=free_probe
    )


def test_over_cap_with_ample_free_space_is_not_still_over(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.cache / "experiments-1d" / "l.bin", 5 * MiB)
    pressed = _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
    assert pressed.still_over is True
    roomy = _prune(roots, FakeUv(roots.uv_cache), free_probe=_roomy, cache_total_cap=MiB)
    assert roomy.still_over is False


def test_dry_run_over_cap_with_ample_free_space_is_not_still_over(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.cache / "junk" / "j.bin", 4 * MiB)
    report = disk_budget.prune_cache(
        Policy(cache_total_cap=MiB), time.monotonic() + 30, roots=roots,
        runner=FakeUv(roots.uv_cache), apply=False, free_probe=_roomy,
    )
    assert report.still_over is False


def test_policy_defaults_and_env_overrides():
    p = Policy()
    assert (p.projects_cap, p.per_session_cap) == (4 * GiB, 1 * GiB)
    assert (p.min_age_hours, p.subagent_max_age_hours, p.transcript_max_age_days) == (24, 24, 7)
    assert (p.cache_total_cap, p.uv_cap, p.hf_cap, p.codex_keep) == (8 * GiB, 3 * GiB, 6 * GiB, 2)
    assert (p.throttle_hours, p.deadline_s) == (6, 25)
    q = Policy.from_env({"COORDINATOR_DISK_BUDGET_UV_CAP": "1024", "COORDINATOR_DISK_BUDGET_CODEX_KEEP": "5",
                         "COORDINATOR_DISK_BUDGET_HF_CAP": "junk"})
    assert q.uv_cap == 1024 and q.codex_keep == 5 and q.hf_cap == 6 * GiB
    assert "COORDINATOR_DISK_BUDGET_HF_CAP" in q.report_only


@pytest.mark.parametrize("registry_text", ['"disk_budget.caps" = "junk"\n', "not = = toml"])
def test_unknown_caps_delete_nothing_in_either_pruner_and_say_so_once(home, _isolated_registry, registry_text):
    (_isolated_registry / "registry.local.toml").write_text(registry_text, encoding="utf-8")
    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(home / "settings")})
    old = 1_500_000_000.0
    files = [
        _file(roots.cache / "junk" / "j.bin", 4 * MiB, old),
        _file(roots.uv_cache / "blob0", 4 * MiB, old),
        _file(roots.huggingface / "models--a--b" / "blobs" / "x", 4 * MiB, old),
        _file(roots.codex_runtimes / "v1" / "f", MiB, old),
        _file(roots.projects / "p" / "s" / "tool-results" / "t.txt", 4 * MiB, old),
    ]
    policy = dataclasses.replace(
        Policy.from_env({}), projects_cap=1, per_session_cap=1, cache_total_cap=1, uv_cap=1, hf_cap=1,
        codex_keep=0,
    )
    runner = FakeUv(roots.uv_cache)
    deadline = time.monotonic() + 30
    projects = disk_budget.prune_projects(policy, deadline, roots=roots, free_probe=_pressed)
    cache = disk_budget.prune_cache(policy, deadline, roots=roots, runner=runner, free_probe=_pressed)
    assert all(f.exists() for f in files)
    assert runner.calls == []
    assert not roots.deletion_log.exists()
    for report in (projects, cache):
        assert (report.freed_bytes, report.per_root, report.deleted) == (0, {}, [])
    assert sum(policy.report_only in line for line in projects.log + cache.log) == 1


@pytest.mark.parametrize("cap", ["uv_cap", "hf_cap"])
def test_report_only_cache_over_cap_stays_over(home, cap):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", MiB)
    _file(roots.huggingface / "models--a--b" / "blobs" / "x", MiB)
    policy = dataclasses.replace(Policy(report_only="x"), **{cap: 1})
    report = disk_budget.prune_cache(
        policy, time.monotonic() + 30, roots=roots, runner=FakeUv(roots.uv_cache), free_probe=_pressed
    )
    assert report.still_over


@pytest.mark.parametrize("reason,word", [("", "deadline"), ("x", "time limit")])
def test_cache_time_limit_line_avoids_deadline_when_report_only(home, reason, word):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", MiB)
    report = disk_budget.prune_cache(Policy(report_only=reason), 0.0, roots=roots, runner=FakeUv(roots.uv_cache))
    assert report.log == [f"{word} reached; sweep resumes next boot"]


def test_resolve_roots_honours_uv_cache_dir(home, tmp_path):
    r = resolve_roots(home=home, environ={"UV_CACHE_DIR": str(tmp_path / "uvx")})
    assert r.uv_cache == tmp_path / "uvx"
    assert r.projects == home / ".claude" / "projects"
    d = resolve_roots(home=home, environ={})
    assert d.uv_cache == home / ".cache" / "uv"
    assert d.codex_runtimes == home / ".cache" / "codex-runtimes"


def test_uv_over_cap_prunes_then_cleans_only_if_still_over(home):
    roots = resolve_roots(home=home, environ={})
    for i in range(4):
        _file(roots.uv_cache / f"blob{i}", 2 * MiB)
    runner = FakeUv(roots.uv_cache, prune_frees=0)
    report = _prune(roots, runner, uv_cap=3 * MiB)
    assert [c[-1] for c in runner.calls] == ["prune", "clean"]
    assert not list(roots.uv_cache.rglob("blob*"))
    assert report.freed_bytes >= 8 * MiB


def test_uv_prune_sufficient_skips_clean(home):
    roots = resolve_roots(home=home, environ={})
    for i in range(4):
        _file(roots.uv_cache / f"blob{i}", 2 * MiB)
    runner = FakeUv(roots.uv_cache, prune_frees=6 * MiB)
    _prune(roots, runner, uv_cap=3 * MiB)
    assert [c[-1] for c in runner.calls] == ["prune"]


def test_uv_under_cap_not_touched(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", MiB)
    runner = FakeUv(roots.uv_cache)
    _prune(roots, runner, uv_cap=3 * MiB)
    assert runner.calls == []


def test_uv_absent_is_logged_and_skipped(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", 5 * MiB)

    def missing(argv, timeout_s):
        raise FileNotFoundError("uv")

    report = _prune(roots, missing, uv_cap=MiB)
    assert any("uv-absent" in line for line in report.log)
    assert (roots.uv_cache / "blob0").exists()


def test_huggingface_keeps_embedder_newest_snapshot(home):
    roots = resolve_roots(home=home, environ={})
    model = roots.huggingface / "models--org--embedder"
    old = _file(model / "snapshots" / "aaa" / "w.bin", 4 * MiB, 1_600_000_000.0)
    new = _file(model / "snapshots" / "bbb" / "w.bin", 4 * MiB, 1_700_000_000.0)
    other = _file(roots.huggingface / "models--org--other" / "snapshots" / "c" / "w.bin", 4 * MiB, 1_500_000_000.0)
    disk_budget.prune_cache(
        Policy(hf_cap=5 * MiB), time.monotonic() + 30, roots=roots, runner=FakeUv(roots.uv_cache),
        embedder_model="org/embedder",
    )
    assert new.exists()
    assert not old.exists()
    assert not other.exists()


def test_codex_runtimes_keeps_newest_two(home):
    roots = resolve_roots(home=home, environ={})
    dirs = []
    for i in range(4):
        d = roots.codex_runtimes / f"v{i}"
        _file(d / "bin", MiB, 1_700_000_000.0 + i)
        os.utime(d, (1_700_000_000.0 + i, 1_700_000_000.0 + i))
        dirs.append(d)
    _prune(roots, FakeUv(roots.uv_cache), codex_keep=2)
    assert [d.exists() for d in dirs] == [False, False, True, True]


def test_infinite_deadline_passes_no_timeout_to_runner(home):
    import math

    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", 5 * MiB)
    seen = []

    def runner(argv, timeout_s):
        seen.append(timeout_s)
        return 0

    disk_budget.prune_cache(Policy(uv_cap=MiB), math.inf, roots=roots, runner=runner)
    assert seen and all(t is None for t in seen)


def test_finite_deadline_passes_bounded_timeout(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", 5 * MiB)
    seen = []

    def runner(argv, timeout_s):
        seen.append(timeout_s)
        return 0

    _prune(roots, runner, uv_cap=MiB)
    assert seen and all(t is not None and t >= 1.0 for t in seen)


def test_total_cap_removes_oldest_unrecognised_dirs_first(home):
    roots = resolve_roots(home=home, environ={})
    _file(roots.uv_cache / "blob0", MiB)
    old = _file(roots.cache / "old-tool" / "a.bin", 4 * MiB, 1_500_000_000.0)
    mid = _file(roots.cache / "mid-tool" / "a.bin", 4 * MiB, 1_600_000_000.0)
    new = _file(roots.cache / "new-tool" / "a.bin", 4 * MiB, 1_700_000_000.0)
    report = _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=6 * MiB)
    assert not old.exists() and not mid.exists()
    assert new.exists()
    assert (roots.uv_cache / "blob0").exists()
    assert report.per_root["cache-other"] == 8 * MiB
    assert report.still_over is False


def test_total_cap_never_removes_a_temp_dir_or_a_dir_holding_one(tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    cache = tmp_path / ".cache"
    for name in ("tmp", "Temp", "holder", "plain"):
        (cache / name).mkdir(parents=True)
    assert [n for n in ("tmp", "Temp", "holder", "plain") if disk_budget_cache._holds_temp_dir(cache / n)] == ["tmp", "Temp"]
    monkeypatch.setenv("TMPDIR", str(cache / "holder" / "session"))
    assert disk_budget_cache._holds_temp_dir(cache / "holder")
    assert not disk_budget_cache._holds_temp_dir(cache / "plain")


def test_an_over_cap_sweep_keeps_the_live_temp_dirs_and_still_removes_a_newer_cache(home, monkeypatch):
    roots = resolve_roots(home=home, environ={})
    named = _file(roots.cache / "tmp" / "codex-sess-x" / "s", 4 * MiB, 1_400_000_000.0)
    configured = _file(roots.cache / "box" / "session" / "lock", 4 * MiB, 1_400_000_000.0)
    junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB, 1_700_000_000.0)
    monkeypatch.setenv("TMPDIR", str(configured.parent))
    _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
    assert named.exists() and configured.exists()
    assert not junk.exists()


@pytest.mark.skipif(os.name == "nt", reason="unix socket")
def test_live_listeners_survive_an_over_cap_sweep():
    import shutil
    import socket
    import tempfile

    base = Path(tempfile.mkdtemp(prefix="dbc", dir="/tmp"))  # external-constraint: a unix socket path is at most 104 bytes
    try:
        roots = resolve_roots(home=base, environ={})
        served = _file(roots.cache / "served" / "a.bin", 4 * MiB, 1_400_000_000.0)
        junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB, 1_500_000_000.0)
        present = _file(roots.cache / "tmp" / "pymp-x" / "a.bin", MiB, 1_300_000_000.0).parent / "s"
        erased = _file(roots.cache / "tmp" / "prh-x" / "a.bin", MiB, 1_300_000_000.0).parent / "h"
        stream = (socket.AF_UNIX, socket.SOCK_STREAM)
        with socket.socket(*stream) as server, socket.socket(*stream) as live, socket.socket(*stream) as orphan:
            server.bind(str(served.parent / "s"))
            live.bind(str(present))
            live.listen()
            orphan.bind(str(erased))
            orphan.listen()
            erased.unlink()
            _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
            with socket.socket(*stream) as client:
                client.connect(str(present))
        assert served.exists() and not junk.exists()
        assert (erased.parent / "a.bin").exists() and not erased.exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_a_folder_in_use_survives_an_over_cap_sweep(home):
    roots = resolve_roots(home=home, environ={})
    clone = _file(roots.cache / "work" / "clone" / ".git" / "HEAD", 4 * MiB, 1_400_000_000.0)
    os.utime(roots.cache / "work", (1_400_000_000.0, 1_400_000_000.0))
    building = _file(roots.cache / "build" / "a.bin", 4 * MiB, time.time() - 3600)
    junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB, 1_500_000_000.0)
    report = _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
    assert clone.exists() and building.exists() and not junk.exists()
    assert report.still_over is True
    assert "cache total: kept work: it holds a git repository" in report.log
    assert "cache total: kept build: it changed in the last 24 hours" in report.log


def test_total_cap_spares_owned_elsewhere_and_embedder_snapshot(home):
    roots = resolve_roots(home=home, environ={})
    ladder = _file(roots.cache / "experiments-1d" / "l.bin", 20 * MiB, 1_400_000_000.0)
    retest = _file(roots.cache / "agent-klabauter-retest-exports" / "r.bin", 20 * MiB, 1_400_000_000.0)
    snap = _file(
        roots.huggingface / "models--org--embedder" / "snapshots" / "bbb" / "w.bin", 4 * MiB, 1_400_000_000.0
    )
    junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB, 1_500_000_000.0)
    report = disk_budget.prune_cache(
        Policy(cache_total_cap=MiB), time.monotonic() + 30, roots=roots,
        runner=FakeUv(roots.uv_cache), embedder_model="org/embedder",
        free_probe=_pressed,
    )
    assert not junk.exists()
    assert ladder.exists() and retest.exists() and snap.exists()
    assert report.still_over is True


def test_total_cap_dry_run_deletes_nothing(home):
    roots = resolve_roots(home=home, environ={})
    junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB)
    report = disk_budget.prune_cache(
        Policy(cache_total_cap=MiB), time.monotonic() + 30, roots=roots,
        runner=FakeUv(roots.uv_cache), apply=False,
        free_probe=_pressed,
    )
    assert junk.exists() and report.still_over is True


def test_paths_outside_owned_subtrees_untouched(home):
    roots = resolve_roots(home=home, environ={})
    ladder = _file(roots.cache / "experiments-1d" / "ladder" / "big.bin", 50 * MiB)
    _file(roots.uv_cache / "blob0", 5 * MiB)
    report = _prune(roots, FakeUv(roots.uv_cache), uv_cap=MiB, cache_total_cap=MiB)
    assert ladder.exists()
    assert report.still_over is True


def _logged(roots):
    return [ln.split("\t") for ln in roots.deletion_log.read_text(encoding="utf-8").splitlines()]


def test_total_cap_never_deletes_the_coordinator_runtime_dir(home, tmp_path):
    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")})
    lock = _file(roots.cache / "coordinator" / "warm" / "abc123" / "warm.json.boot.lock", 4 * MiB, 1_400_000_000.0)
    junk = _file(roots.cache / "junk" / "j.bin", 4 * MiB, 1_500_000_000.0)
    report = _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
    assert lock.exists() and lock.parent.stat().st_mode & 0o700 == 0o700
    assert not junk.exists()
    assert report.still_over is True


def test_every_applied_deletion_appends_path_bytes_reason(home, tmp_path):
    settings = tmp_path / "settings"
    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(settings)})
    assert roots.deletion_log == settings / "disk-budget" / "deletions.log"
    old = _file(roots.cache / "old-tool" / "a.bin", 4 * MiB, 1_500_000_000.0)
    _file(roots.cache / "new-tool" / "a.bin", 4 * MiB, 1_700_000_000.0)
    for n in range(4):
        _file(roots.codex_runtimes / f"v{n}" / "r.bin", 10, 1_600_000_000.0 + n)
    _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=6 * MiB)
    rows = _logged(roots)
    by_path = {r[3]: r for r in rows}
    assert not old.exists()
    assert by_path[str(old.parent)][1:3] == [str(4 * MiB), "cache-total-over-cap-unrecognised"]
    assert {Path(p).name for p in by_path if "codex-runtimes" in p} == {"v0", "v1"}
    assert all(len(r) == 4 for r in rows)


def test_dry_run_writes_no_deletion_log(home, tmp_path):
    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")})
    _file(roots.cache / "junk" / "j.bin", 4 * MiB)
    disk_budget.prune_cache(
        Policy(cache_total_cap=MiB), time.monotonic() + 30, roots=roots,
        runner=FakeUv(roots.uv_cache), apply=False, free_probe=_pressed,
    )
    assert not roots.deletion_log.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
def test_unremovable_dir_keeps_owner_rwx_when_delete_fails(home, tmp_path):
    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")})
    _file(roots.cache / "junk" / "sub" / "j.bin", 4 * MiB)
    os.utime(roots.cache / "junk", (1_700_000_000.0, 1_700_000_000.0))
    (roots.cache / "junk" / "sub").chmod(0o500)
    try:
        _prune(roots, FakeUv(roots.uv_cache), cache_total_cap=MiB)
        assert not (roots.cache / "junk").exists()
    finally:
        for p in (roots.cache / "junk" / "sub", roots.cache / "junk"):
            if p.exists():
                p.chmod(0o700)


def test_projects_deletions_are_logged(home, tmp_path, monkeypatch):
    import disk_budget_projects

    roots = resolve_roots(home=home, environ={"COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")})

    def fake(*_a, **_k):
        report = disk_budget.SweepReport()
        report.deleted.append(("subagent", "/p/s.jsonl", 123, "age"))
        return report

    monkeypatch.setattr(disk_budget_projects, "prune_projects", fake)
    disk_budget.prune_projects(Policy(), time.monotonic() + 30, roots=roots)
    assert _logged(roots)[0][1:] == ["123", "projects:subagent:age", "/p/s.jsonl"]
