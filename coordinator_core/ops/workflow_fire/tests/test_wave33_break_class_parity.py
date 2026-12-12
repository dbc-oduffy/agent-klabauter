"""Regression tests for Wave 3.3 dogfood and cross-family parity break-class fixes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest

from coordinator_core.codex_runner import codex_spawn_env, review
from coordinator_core.ops.workflow_fire import wait


def _load_headless_em_launch():
    path = Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "headless-em-launch.py"
    bin_dir = str(path.parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    spec = importlib.util.spec_from_file_location("headless_em_launch_test_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_headless_view_handles_null_run_id_without_type_error(tmp_path: Path) -> None:
    record = {
        "executor": "headless",
        "run_id": None,
        "fire_id": "eb32b86939db49e3883320b06d71f78c",
        "repo_root": str(tmp_path),
    }
    assert wait._headless_view(record) is None
    assert wait._headless_view({**record, "run_id": "ask-1", "fire_id": None}) is None


def test_review_build_env_preserves_warm_runtime_base_and_settings_home() -> None:
    src = {
        "PATH": "/usr/bin",
        "COORDINATOR_SETTINGS_HOME": "/tmp/settings-home",
        "COORDINATOR_WARM_RUNTIME_BASE": "/tmp/warm-base",
    }
    out = review._build_env(src, windows=False)
    assert out["COORDINATOR_SETTINGS_HOME"] == "/tmp/settings-home"
    assert out["COORDINATOR_WARM_RUNTIME_BASE"] == "/tmp/warm-base"


def test_isolate_codex_home_concurrent_threads_do_not_collide_on_part_files(tmp_path: Path) -> None:
    real = tmp_path / "real-codex"
    real.mkdir()
    (real / "auth.json").write_text('{"token":"abc"}\n', encoding="utf-8")
    (real / "hooks.json").write_text("{}\n", encoding="utf-8")
    (real / "config.toml").write_text(
        f"[hooks.state.'{real / 'hooks.json'}:pre_tool_use:0:0']\ntrusted_hash = 'deadbeef'\n",
        encoding="utf-8",
    )
    writable = tmp_path / "repo"
    writable.mkdir()

    def worker(_i: int) -> str:
        env = {"PATH": "/usr/bin"}
        codex_spawn_env._isolate_codex_home(
            env,
            writable,
            {"CODEX_HOME": str(real)},
            worker=True,
        )
        return env["CODEX_HOME"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        homes = list(pool.map(worker, range(16)))
    isolated = Path(homes[0])
    assert (isolated / "auth.json").read_text(encoding="utf-8") == '{"token":"abc"}\n'
    assert str(isolated / "hooks.json") in (isolated / "config.toml").read_text(encoding="utf-8")
    assert list(isolated.glob("*.part")) == []


def test_muse_launch_args_deduplicates_leading_exec() -> None:
    hel = _load_headless_em_launch()
    without_exec = hel._muse_launch_args(["--prompt", "hi"], {})
    with_exec = hel._muse_launch_args(["exec", "--prompt", "hi"], {})
    assert without_exec[0] == "exec"
    assert with_exec[0] == "exec"
    assert with_exec.count("exec") == 1
    assert without_exec.count("exec") == 1
    assert with_exec[-2:] == ["--prompt", "hi"]


def test_muse_launch_includes_settings_bin_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hel = _load_headless_em_launch()
    settings_home = tmp_path / "settings"
    bin_dir = settings_home / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    env = {"PATH": "/usr/bin", "COORDINATOR_SETTINGS_HOME": str(settings_home)}
    rc = hel.launch(
        "muse",
        ["--prompt", "hi"],
        which=lambda _n: None,
        environ=env,
        platform="linux",
        prepare_only=True,
        native_executable="muse",
        session_id="muse-path-1",
        cwd=str(tmp_path),
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert str(bin_dir) in plan["environment"]["PATH"].split(os.pathsep)
