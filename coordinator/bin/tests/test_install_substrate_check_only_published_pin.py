"""Combined public argv under check-only: a stamped root is imported and censused, a refused root names itself, both write nothing.

Runs `COORDINATOR_ENGINE_ROOT=<root> install-substrate.py --engine-root <root>` with `--check-only` and with
`CHECK_ONLY=1` under a temp HOME, settings home, LOCALAPPDATA and profile; a before/after name-and-bytes
snapshot of every bounded root (engine root included) must be identical.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TRAMPOLINE = _REPO_ROOT / "coordinator" / "lib" / "install-substrate.py"
_CACHE_SENTINEL = b'{"root": "/cached/other/root", "resolution_class": "stale"}\n'
_PROFILE_SENTINEL = b"profile-sentinel\n"
_MODES = [(True, False), (False, True)]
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


def _stamped_engine(tmp_path: Path) -> Path:
    """A stamped engine whose `coordinator/lib` lacks `claude-home`, so all four template dirs are absent."""
    engine = tmp_path / "published-engine"
    pkg = engine / "coordinator_core"
    pkg.mkdir(parents=True)
    (pkg / "_engine_stamp").write_text("sha:test+published", encoding="utf-8")
    real_pkg = _REPO_ROOT / "coordinator_core"
    real_init = real_pkg / "__init__.py"
    (pkg / "__init__.py").write_text(
        f"__path__.append({str(real_pkg)!r})\n"
        f"exec(compile(open({str(real_init)!r}, encoding='utf-8').read(), {str(real_init)!r}, 'exec'), globals())\n",
        encoding="utf-8",
    )
    coord = engine / "coordinator"
    lib = coord / "lib"
    lib.mkdir(parents=True)
    try:
        for entry in (_REPO_ROOT / "coordinator").iterdir():
            if entry.name != "lib":
                (coord / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        for entry in (_REPO_ROOT / "coordinator" / "lib").iterdir():
            if entry.name != "claude-home":
                (lib / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    return engine


def _tree(*roots: Path) -> dict[str, bytes | None]:
    seen: dict[str, bytes | None] = {}
    for root in roots:
        seen[str(root)] = None
        for p in sorted(root.rglob("*")):
            seen[str(p)] = p.read_bytes() if p.is_file() and not p.is_symlink() else None
    return seen


class _Box:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.settings = tmp_path / "isolated-settings-home"
        self.local = tmp_path / "localappdata"
        self.plugin = tmp_path / "plugin"
        for d in (self.home / ".claude", self.settings, self.plugin / "lib", self.plugin / "templates"):
            d.mkdir(parents=True)
        (self.local / "coordinator").mkdir(parents=True)
        (self.local / "coordinator" / "dispatch-root-cache.json").write_bytes(_CACHE_SENTINEL)
        (self.home / ".claude" / "profile-sentinel").write_bytes(_PROFILE_SENTINEL)

    def snapshot(self, engine: Path) -> dict[str, bytes | None]:
        return _tree(self.home, self.settings, self.local, engine)

    def run(self, engine_root: str, *, flag: bool, env_check_only: bool):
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
        argv = [sys.executable, str(_TRAMPOLINE), "--engine-root", engine_root]
        if flag:
            argv.append("--check-only")
        return subprocess.run(argv, env=env, cwd=str(self.tmp), capture_output=True, text=True, timeout=240)


@pytest.mark.parametrize("flag,env_check_only", _MODES)
def test_positive_receipt_prints_root_module_templates_and_family_forms(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    box = _Box(tmp_path)
    engine = _stamped_engine(tmp_path)
    before = box.snapshot(engine)

    proc = box.run(str(engine), flag=flag, env_check_only=env_check_only)

    assert box.snapshot(engine) == before, (proc.stdout, proc.stderr)
    out = proc.stdout
    assert f"engine root={engine} " in out, (out, proc.stderr)
    origin = out.split("substrate module=", 1)[1].splitlines()[0]
    assert Path(origin) == _REPO_ROOT / "coordinator_core" / "install" / "substrate.py"
    for sub in (
        f"{box.plugin}/templates/machine-local",
        f"{box.plugin}/templates/bin",
        f"{engine}/coordinator/lib/claude-home",
        f"{box.plugin}/templates/setup",
    ):
        assert f"check-only: missing required directory {sub}" in proc.stderr, proc.stderr
    family = [ln for ln in out.splitlines() if "check-only: resolver family " in ln]
    assert family, out
    assert all(ln.split(": ")[-1].split(" ")[0] in ("present", "missing") for ln in family), family
    assert any("resolve-coordinator-clone" in ln and ": missing (" in ln for ln in family), family
    assert str(box.settings / "bin") in family[0]
    assert not (box.settings / "state").exists()


@pytest.mark.parametrize("flag,env_check_only", _MODES)
def test_refused_root_names_itself_without_fallback_and_writes_nothing(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    box = _Box(tmp_path)
    good = _stamped_engine(tmp_path)
    refused = tmp_path / "unstamped-engine"
    (refused / "coordinator_core").mkdir(parents=True)
    before = box.snapshot(refused)
    good_before = _tree(good)

    proc = box.run(str(refused), flag=flag, env_check_only=env_check_only)

    assert proc.returncode != 0, (proc.stdout, proc.stderr)
    assert f"Resolved root: {refused}" in proc.stderr, proc.stderr
    assert str(good) not in proc.stderr + proc.stdout
    assert "check-only: engine root=" not in proc.stdout
    assert "Detail:" not in proc.stderr
    assert not (box.settings / "state").exists()
    assert box.snapshot(refused) == before
    assert _tree(good) == good_before


def test_refused_root_without_check_only_still_logs(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    refused = tmp_path / "unstamped-engine"
    (refused / "coordinator_core").mkdir(parents=True)

    proc = box.run(str(refused), flag=False, env_check_only=False)

    assert proc.returncode != 0
    assert (box.settings / "state" / "engine-unreachable.log").is_file()
