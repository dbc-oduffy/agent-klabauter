"""`_machine_local.py` read verbs are bounded: declared keys never spawn or scan,
git stalls cannot outlast the deadline, and `dump` memory is O(keys)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_spec = importlib.util.spec_from_file_location("_machine_local_bounded_under_test", _IMPL)
_ml = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _ml
_spec.loader.exec_module(_ml)


def _toml_path(p: Path) -> str:
    return str(p).replace("\\", "/")


@pytest.fixture
def reg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "reg"
    d.mkdir()
    for k in [k for k in os.environ if k.startswith("REPO_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(d))
    monkeypatch.setattr(_ml, "_deadline_at", None)
    return d


def _boom(*a, **k):
    raise AssertionError("subprocess spawned")


def _refuse_search_root_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on listing anything under the search root; other directories list normally."""
    root = os.path.normcase(str(tmp_path / "roots"))
    real_listdir = os.listdir

    def guarded(path=".", *a, **k):
        if os.path.normcase(str(path)).startswith(root):
            raise AssertionError("search root scanned")
        return real_listdir(path, *a, **k)

    monkeypatch.setattr(os, "listdir", guarded)


def _search_root_with_candidates(tmp_path: Path, reg: Path, slug: str, n: int) -> None:
    root = tmp_path / "roots"
    for i in range(n):
        c = root / f"copy{i}"
        (c / ".claude-plugin").mkdir(parents=True)
        (c / ".claude-plugin" / "marketplace.json").write_text(f'{{"name": "{slug}"}}')
    (reg / "search-roots.toml").write_text(f'{sys.platform} = ["{_toml_path(root)}"]\n')


def test_declared_registry_key_resolves_with_zero_spawns(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "declared"
    target.mkdir()
    (reg / "registry.local.toml").write_text(f'"repos.foo" = "{_toml_path(target)}"\n')
    _search_root_with_candidates(tmp_path, reg, "foo", 3)
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    _refuse_search_root_scan(tmp_path, monkeypatch)
    rc, val = _ml.resolve_one("repos.foo")
    assert rc == 0 and Path(val) == target


def test_declared_path_exception_resolves_with_zero_spawns(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "exc"
    target.mkdir()
    (reg / "path-exceptions.toml").write_text(f'[{sys.platform}]\nfoo = "{_toml_path(target)}"\n')
    _search_root_with_candidates(tmp_path, reg, "foo", 2)
    monkeypatch.setattr(subprocess, "run", _boom)
    _refuse_search_root_scan(tmp_path, monkeypatch)
    rc, val = _ml.resolve_one("repos.foo")
    assert rc == 0 and Path(val) == target


def test_undeclared_key_still_autodiscovers(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _search_root_with_candidates(tmp_path, reg, "bar", 1)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    rc, val = _ml.resolve_one("repos.bar")
    assert rc == 0 and val.endswith("copy0")


def test_search_root_scan_guard_refuses_an_undeclared_key(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _search_root_with_candidates(tmp_path, reg, "bar", 1)
    _refuse_search_root_scan(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match="search root scanned"):
        _ml.resolve_one("repos.bar")


@pytest.mark.deliberate_wall_clock(reason="the wall-clock deadline a stalled git cannot overrun is the behaviour under test")
def test_stalled_git_cannot_push_get_past_deadline(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _search_root_with_candidates(tmp_path, reg, "baz", 4)
    calls = []

    def stalled_git(cmd, **kw):
        calls.append(kw["timeout"])
        time.sleep(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(subprocess, "run", stalled_git)
    monkeypatch.setattr(_ml, "_deadline_at", time.monotonic() + 0.4)
    t0 = time.monotonic()
    rc, msg = _ml.resolve_one("repos.baz")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert rc == _ml.EXIT_TIMEOUT == 4
    assert msg.startswith("machine-local-timeout:") and "deadline exceeded" in msg
    assert "machine-local set repos." in msg
    assert max(calls) <= 0.4 + 1e-6


def test_in_process_get_deadline_is_typed_timeout_not_absence(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _search_root_with_candidates(tmp_path, reg, "qux", 2)
    monkeypatch.setattr(_ml, "_deadline_at", time.monotonic() - 1)
    monkeypatch.setattr(sys, "argv", ["machine-local", "get", "repos.qux", "--default", "fallback"])
    rc = _ml.main()
    cap = capsys.readouterr()
    assert rc == _ml.EXIT_TIMEOUT
    assert cap.err.startswith("machine-local-timeout:") and "fallback" not in cap.out


def test_keys_set_only_timeout_is_typed_not_omitted(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "declared"
    target.mkdir()
    (reg / "registry.local.toml").write_text(
        f'"repos.alpha" = "{_toml_path(target)}"\n"repos.beta" = "{_toml_path(target)}"\n'
    )
    monkeypatch.setattr(sys, "argv", ["machine-local", "keys", "--set-only"])
    assert _ml.main() == 0
    assert capsys.readouterr().out.split() == ["repos.alpha", "repos.beta"]

    real = _ml.resolve_one

    def stalled_beta(k, layers=None):
        if k == "repos.beta":
            return _ml.EXIT_TIMEOUT, "machine-local-timeout: deadline exceeded"
        return real(k, layers)

    monkeypatch.setattr(_ml, "resolve_one", stalled_beta)
    assert _ml.main() == _ml.EXIT_TIMEOUT
    cap = capsys.readouterr()
    assert cap.err.startswith("machine-local-timeout:") and "repos.beta" not in cap.out


def test_unset_key_stays_exit_1(reg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    rc, _ = _ml.resolve_one("repos.nothere")
    assert rc == _ml.EXIT_NOT_FOUND


def test_oversize_registry_file_is_refused(reg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ml, "_MAX_TOML_BYTES", 100)
    (reg / "registry.local.toml").write_text("# " + "x" * 500 + "\n")
    with pytest.raises(SystemExit) as ei:
        _ml._load_toml(str(reg / "registry.local.toml"))
    assert ei.value.code == _ml.EXIT_OPERATIONAL


def test_dump_peak_memory_is_bounded_for_many_keys(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    lines = []
    for i in range(1500):
        t = tmp_path / f"r{i}"
        t.mkdir()
        lines.append(f'"repos.k{i}" = "{_toml_path(t)}"')
        lines.append(f'"paths.p{i}" = "v{i}"')
    (reg / "registry.local.toml").write_text("\n".join(lines) + "\n")
    fake_ml = tmp_path / "machine-local-big"
    for i in range(300):
        (fake_ml / "tools" / f"d{i}").mkdir(parents=True)
        (fake_ml / "tools" / f"d{i}" / "blob.bin").write_bytes(b"\0" * 20000)
    monkeypatch.setattr(sys, "argv", ["machine-local", "dump"])
    tracemalloc.start()
    try:
        assert _ml.main() == 0
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    out = capsys.readouterr().out
    assert out.count('"repos.k') == 1500
    assert peak < 40 * 1024 * 1024, peak


def test_declared_key_with_slow_target_stat_still_resolves(reg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "slow"
    target.mkdir()
    (reg / "path-exceptions.toml").write_text(f'[{sys.platform}]\nfoo = "{_toml_path(target)}"\n')
    monkeypatch.setattr(_ml, "_scan_budget_s", 0.8)
    real_exists = Path.exists

    def slow_exists(self, *a, **k) -> bool:
        time.sleep(1.0)
        return real_exists(self, *a, **k)

    monkeypatch.setattr(Path, "exists", slow_exists)
    rc, val = _ml.resolve_one("repos.foo")
    assert rc == 0 and Path(val) == target
