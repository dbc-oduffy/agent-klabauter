"""install-substrate under check-only must not touch the dispatch-root launcher cache.

Pins both sides: check-only (CLI flag, CHECK_ONLY env, public trampoline) leaves a seeded
cache byte- and name-identical and names the would-write; a real run still writes the bake.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import substrate

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRAMPOLINE = _REPO_ROOT / "coordinator" / "lib" / "install-substrate.py"
_SENTINEL = b"SENTINEL-not-json\n"


def _plugin_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / "lib").mkdir(parents=True)
    (root / "templates").mkdir()
    return root


def _seed_cache(local: Path, payload: bytes = _SENTINEL) -> Path:
    cache_dir = local / substrate._DISPATCH_ROOT_CACHE_DIRNAME
    cache_dir.mkdir(parents=True)
    cache = cache_dir / substrate._DISPATCH_ROOT_CACHE_FILENAME
    cache.write_bytes(payload)
    return cache


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in directory.iterdir()}


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    local = tmp_path / "localappdata"
    home = tmp_path / "home"
    home.mkdir()
    engine = tmp_path / "engine"
    engine.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(_plugin_root(tmp_path)))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CHECK_ONLY", raising=False)
    monkeypatch.setattr(
        substrate, "_engine_root_or_raise", lambda: (str(engine), "explicit-test")
    )
    return {"local": local, "engine": engine}


def test_check_only_flag_leaves_cache_untouched_and_names_would_write(
    box: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    cache = _seed_cache(box["local"])
    before = _snapshot(cache.parent)

    substrate.run(check_only=True)

    assert _snapshot(cache.parent) == before
    out = capsys.readouterr().out
    assert f"would write dispatch-root bake {cache}" in out
    assert f"root={box['engine']}" in out
    assert f"engine root={box['engine']}" in out
    assert f"substrate module={Path(substrate.__file__).resolve()}" in out


def test_check_only_env_leaves_cache_untouched_and_names_would_write(
    box: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CHECK_ONLY", "1")
    cache = _seed_cache(box["local"])
    before = _snapshot(cache.parent)

    substrate.run()

    assert _snapshot(cache.parent) == before
    assert f"would write dispatch-root bake {cache}" in capsys.readouterr().out


def test_check_only_emits_child_path_and_process_home_census(
    box: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    substrate.run(check_only=True)

    out = capsys.readouterr().out
    assert "check-only: child PATH canonical-bin" in out
    assert "check-only: child PATH legacy-bin" in out
    assert "check-only: process home this-process:" in out


def test_real_run_emits_no_census_lines(box: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _seed_cache(box["local"])

    substrate.run()

    assert "child PATH" not in capsys.readouterr().out


def test_check_only_creates_no_cache_dir_when_absent(box: dict[str, Path]) -> None:
    substrate.run(check_only=True)

    assert not box["local"].exists()


def test_real_run_still_writes_the_bake(box: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    cache = _seed_cache(box["local"])

    substrate.run()

    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert payload["root"] == str(box["engine"])
    assert payload["resolution_class"] == "explicit-test"
    assert [p.name for p in cache.parent.iterdir()] == [cache.name]
    assert "would write dispatch-root bake" not in capsys.readouterr().out


def _stamped_working_tree_engine(tmp_path: Path) -> Path:
    """A stamped engine root whose `coordinator_core` package resolves its submodules from
    this working tree, so the trampoline runs the code under test, not a published mirror."""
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
    (engine / "coordinator").symlink_to(_REPO_ROOT / "coordinator", target_is_directory=True)
    return engine


def _tree(*roots: Path) -> list[str]:
    return sorted(str(p) for r in roots if r.exists() for p in [r, *r.rglob("*")])


def _run_trampoline(
    tmp_path: Path, local: Path, engine_root: str, *, flag: bool, env_check_only: bool
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "tramp-home"
    home.mkdir(exist_ok=True)
    env = {
        k: v for k, v in os.environ.items() if k not in ("CHECK_ONLY", "COORDINATOR_ENGINE_ROOT")
    }
    env.update(
        {
            "LOCALAPPDATA": str(local),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "COORDINATOR_SETTINGS_HOME": str(tmp_path / "tramp-settings"),
            "COORDINATOR_ENGINE_ROOT": engine_root,
            "CLAUDE_PLUGIN_ROOT": str(_plugin_root(tmp_path)),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if env_check_only:
        env["CHECK_ONLY"] = "1"
    argv = [sys.executable, str(_TRAMPOLINE), "--engine-root", engine_root]
    if flag:
        argv.append("--check-only")
    return subprocess.run(
        argv, env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=240,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize("flag,env_check_only", [(True, False), (False, True)])
def test_trampoline_check_only_leaves_cache_byte_and_name_identical(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    engine_root = str(_stamped_working_tree_engine(tmp_path))
    local = tmp_path / "localappdata"
    cached = {"stamp": "", "registry_mtime": [0.0, 0.0, 0.0], "root": "/cached/other/root",
              "resolution_class": "stale"}
    cache = _seed_cache(local, json.dumps(cached).encode("utf-8"))
    before = _snapshot(cache.parent)
    tree_before = sorted(str(p.relative_to(local)) for p in local.rglob("*"))
    (tmp_path / "tramp-home").mkdir(exist_ok=True)
    roots_before = _tree(tmp_path / "tramp-home", tmp_path / "tramp-settings", Path(engine_root))

    proc = _run_trampoline(tmp_path, local, engine_root, flag=flag, env_check_only=env_check_only)

    assert _snapshot(cache.parent) == before
    assert sorted(str(p.relative_to(local)) for p in local.rglob("*")) == tree_before
    assert _tree(tmp_path / "tramp-home", tmp_path / "tramp-settings", Path(engine_root)) == roots_before
    out = proc.stdout
    assert f"would write dispatch-root bake {cache}" in out, (out, proc.stderr)
    selected = out.split("engine root=", 1)[1].split(" substrate module=", 1)[0]
    assert Path(selected).is_dir()
    assert selected == engine_root
    assert selected != cached["root"]
    assert f"(root={selected}," in out
    module_origin = out.split("substrate module=", 1)[1].splitlines()[0]
    assert Path(module_origin) == _REPO_ROOT / "coordinator_core" / "install" / "substrate.py"
    assert "check-only: templates root=" in out, (out, proc.stderr)


@pytest.mark.parametrize("flag,env_check_only", [(True, False), (False, True)])
def test_trampoline_refused_root_writes_nothing_and_names_the_root(
    tmp_path: Path, flag: bool, env_check_only: bool
) -> None:
    refused = tmp_path / "unstamped-engine"
    refused.mkdir()
    local = tmp_path / "localappdata"
    cache = _seed_cache(local, _SENTINEL)
    before = _snapshot(cache.parent)
    (tmp_path / "tramp-home").mkdir(exist_ok=True)
    roots = (tmp_path / "tramp-home", tmp_path / "tramp-settings", refused)
    roots_before = _tree(*roots)

    proc = _run_trampoline(tmp_path, local, str(refused), flag=flag, env_check_only=env_check_only)

    assert proc.returncode != 0
    assert _snapshot(cache.parent) == before
    assert _tree(*roots) == roots_before
    assert not (tmp_path / "tramp-settings").exists()
    assert str(refused) in proc.stderr, proc.stderr


def test_check_only_reports_assemble_entry_points_and_legacy_bin_only_finding(
    box: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordinator_core import _settings_home as sh

    canonical = sh.settings_home_selection().root
    legacy = canonical.parent / sh.LEGACY_SETTINGS_DIR_NAME
    monkeypatch.setenv("PATH", str(legacy / "bin"))

    substrate.run(check_only=True)

    out = capsys.readouterr().out
    assert "check-only: child PATH finding: legacy-bin-only" in out
    for form in ("baton-assemble", "baton-assemble.exe",
                 "workstream-complete-assemble", "workstream-complete-assemble.exe"):
        line = next(ln for ln in out.splitlines() if f"assemble entry {form}:" in ln)
        assert "command=unresolved" in line
        assert f"pid={os.getpid()}" in line and "born=" in line


def test_main_refuses_conflicting_engine_roots_before_any_write(
    box: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other-engine"
    other.mkdir()
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(box["engine"]))
    ran: list[bool] = []
    monkeypatch.setattr(substrate, "run", lambda **kw: ran.append(True) or 0)

    rc = substrate.main(["--engine-root", str(other), "--check-only"])

    assert rc == 1 and not ran
    err = capsys.readouterr().err
    assert "engine-root-conflict" in err and str(other) in err and str(box["engine"]) in err
    assert not box["local"].exists()


def test_main_proceeds_when_engine_roots_agree(
    box: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(box["engine"]))
    seen: list[str | None] = []
    monkeypatch.setattr(
        substrate, "run", lambda **kw: seen.append(os.environ.get("COORDINATOR_ENGINE_ROOT")) or 0
    )

    assert substrate.main(["--engine-root", str(box["engine"]), "--check-only"]) == 0
    assert seen == [str(box["engine"])]
