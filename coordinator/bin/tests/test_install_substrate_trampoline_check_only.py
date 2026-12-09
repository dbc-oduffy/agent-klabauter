"""The public install-substrate trampoline under check-only writes nothing, on success and on refusal.

Pins both sides: `--check-only` and `CHECK_ONLY=1` leave the temp HOME, settings home and
LOCALAPPDATA cache byte- and name-identical (no failure log, no bake, no bytecode), while a
real refusal still writes `state/engine-unreachable.log`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TRAMPOLINE = _REPO_ROOT / "coordinator" / "lib" / "install-substrate.py"
_SENTINEL = b"SENTINEL-not-json\n"
_CAP_ENV = {
    k: "4"
    for k in (
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    )
}


def _stamped_working_tree_engine(tmp_path: Path) -> Path:
    engine = tmp_path / "stamped-engine"
    pkg = engine / "coordinator_core"
    pkg.mkdir(parents=True)
    (pkg / "_engine_stamp").write_text("sha:test+tmp", encoding="utf-8")
    real_pkg = _REPO_ROOT / "coordinator_core"
    real_init = real_pkg / "__init__.py"
    (pkg / "__init__.py").write_text(
        f"__path__.append({str(real_pkg)!r})\n"
        f"exec(compile(open({str(real_init)!r}, encoding='utf-8').read(), {str(real_init)!r}, 'exec'), globals())\n",
        encoding="utf-8",
    )
    try:
        (engine / "coordinator").symlink_to(_REPO_ROOT / "coordinator", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    return engine


def _tree(*roots: Path) -> dict[str, bytes | None]:
    seen: dict[str, bytes | None] = {}
    for root in roots:
        for p in sorted(root.rglob("*")):
            seen[str(p)] = p.read_bytes() if p.is_file() else None
    return seen


class _Box:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.settings = tmp_path / "settings-home"
        self.local = tmp_path / "localappdata"
        self.plugin = tmp_path / "plugin"
        for d in (self.home, self.settings, self.plugin / "lib", self.plugin / "templates"):
            d.mkdir(parents=True)
        cache_dir = self.local / "coordinator"
        cache_dir.mkdir(parents=True)
        self.cache = cache_dir / "dispatch-root-cache.json"
        self.cache.write_bytes(_SENTINEL)

    def snapshot(self) -> dict[str, bytes | None]:
        return _tree(self.home, self.settings, self.local)

    def run(
        self,
        engine_root: str,
        *,
        flag: bool,
        env_check_only: bool,
        check_only: bool = True,
        explicit_root: str | None = None,
    ):
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP") if k in os.environ}
        env.update(_CAP_ENV)
        env.update(
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "CLAUDE_HOME": str(self.home),
                "COORDINATOR_SETTINGS_HOME": str(self.settings),
                "LOCALAPPDATA": str(self.local),
                "COORDINATOR_ENGINE_ROOT": engine_root,
                "CLAUDE_PLUGIN_ROOT": str(self.plugin),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        if env_check_only:
            env["CHECK_ONLY"] = "1"
        argv = [sys.executable, str(_TRAMPOLINE), "--engine-root", explicit_root or engine_root]
        if flag:
            argv.append("--check-only")
        return subprocess.run(
            argv, env=env, cwd=str(self.tmp), capture_output=True, text=True, timeout=240
        )


@pytest.mark.parametrize("flag,env_check_only", [(True, False), (False, True)])
def test_success_path_writes_nothing_and_census_names_roots(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    box = _Box(tmp_path)
    engine_root = str(_stamped_working_tree_engine(tmp_path))
    before = box.snapshot()

    proc = box.run(engine_root, flag=flag, env_check_only=env_check_only)

    assert box.snapshot() == before, (proc.stdout, proc.stderr)
    out = proc.stdout
    assert f"engine root={engine_root} " in out, (out, proc.stderr)
    origin = out.split("substrate module=", 1)[1].splitlines()[0]
    assert Path(origin) == _REPO_ROOT / "coordinator_core" / "install" / "substrate.py"
    assert f"templates root={box.plugin / 'templates'}" in out
    for sub in ("templates/machine-local", "templates/bin", "templates/setup"):
        assert f"check-only: missing required directory {box.plugin / sub}" in proc.stderr, proc.stderr


@pytest.mark.parametrize("flag,env_check_only", [(True, False), (False, True)])
def test_refusal_path_writes_no_failure_log_and_prints_to_stderr(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    box = _Box(tmp_path)
    unstamped = tmp_path / "unstamped-engine"
    (unstamped / "coordinator_core").mkdir(parents=True)
    before = box.snapshot()

    proc = box.run(str(unstamped), flag=flag, env_check_only=env_check_only)

    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "engine route:" in proc.stderr
    assert "Detail:" not in proc.stderr
    assert not (box.settings / "state" / "engine-unreachable.log").exists()
    assert box.snapshot() == before


def test_refusal_without_check_only_still_writes_the_failure_log(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    unstamped = tmp_path / "unstamped-engine"
    (unstamped / "coordinator_core").mkdir(parents=True)

    proc = box.run(str(unstamped), flag=False, env_check_only=False)

    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert (box.settings / "state" / "engine-unreachable.log").is_file()
    assert "Detail:" in proc.stderr


def test_explicit_root_differs_from_cached_root_and_cache_is_unchanged(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    box.cache.write_bytes(b'{"root": "/cached/other/root", "resolution_class": "stale"}\n')
    engine_root = str(_stamped_working_tree_engine(tmp_path))
    before = box.snapshot()

    proc = box.run(engine_root, flag=True, env_check_only=False)

    assert f"engine root={engine_root} " in proc.stdout, (proc.stdout, proc.stderr)
    assert "/cached/other/root" not in proc.stdout.split("engine root=", 1)[1].split(" ", 1)[0]
    assert box.snapshot() == before


def test_conflicting_pinned_and_explicit_roots_are_refused_before_any_write(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    pinned = str(_stamped_working_tree_engine(tmp_path))
    other = tmp_path / "other-engine"
    other.mkdir()
    before = box.snapshot()

    proc = box.run(pinned, flag=True, env_check_only=False, explicit_root=str(other))

    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "engine-root-conflict" in proc.stderr
    assert pinned in proc.stderr and str(other) in proc.stderr
    assert "check-only: engine root=" not in proc.stdout
    assert box.snapshot() == before


def test_substrate_main_refuses_conflicting_selectors_and_accepts_identical(
    monkeypatch, tmp_path: Path
) -> None:
    from coordinator_core.install import substrate

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    calls: list[str | None] = []
    monkeypatch.setattr(
        substrate, "run", lambda **_: calls.append(os.environ.get("COORDINATOR_ENGINE_ROOT")) or 0
    )
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(a))

    assert substrate.main(["--check-only", "--engine-root", str(b)]) == 1
    assert calls == []
    assert substrate.main(["--check-only", "--engine-root", str(a)]) == 0
    assert calls == [str(a)]
