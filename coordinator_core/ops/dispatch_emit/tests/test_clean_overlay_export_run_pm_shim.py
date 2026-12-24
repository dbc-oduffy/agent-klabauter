"""`--export-run` resolves its command's package manager to a launchable form and refuses a `.ps1`-only one."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core import win_portability
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


def _wire(monkeypatch, tmp_path: Path, shims: Path) -> dict:
    record = cov.measured_rev_record_path(tmp_path, "r1")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"paths": []}), encoding="utf-8")
    seen: dict = {"exports": 0}

    def fake_run_in_export(root, run_id, paths, argv, overrides=None):
        seen["exports"] += 1
        seen["argv"] = list(argv)
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    monkeypatch.setattr(win_portability, "_is_windows", lambda: True)
    # The faked Windows would leak Windows Popen flags into the POSIX dirty-path git spawn.
    monkeypatch.setattr(cov, "dirty_path_count", lambda root: 0)
    monkeypatch.setenv("PATH", str(shims))
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: (list(paths), {}))
    monkeypatch.setattr(cov, "run_in_export", fake_run_in_export)
    return seen


def _main(tmp_path: Path) -> int:
    return cov.main(["--export-run", "--run-id", "r1", "--repo-root", str(tmp_path), "--", "pnpm", "test"])


def test_a_ps1_only_pnpm_is_refused_before_any_export(monkeypatch, tmp_path: Path, capsys) -> None:
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "pnpm.ps1").write_text("")
    seen = _wire(monkeypatch, tmp_path, shims)
    assert _main(tmp_path) == 2
    err = capsys.readouterr().err
    assert f"{cov.EXPORT_INFRA_LINE} [launch]" in err and "pnpm.ps1" in err and "corepack enable" in err
    assert seen["exports"] == 0


def test_pnpm_cmd_is_spawned_bare_when_both_shims_exist(monkeypatch, tmp_path: Path) -> None:
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "pnpm.ps1").write_text("")
    (shims / "pnpm.cmd").write_text("")
    seen = _wire(monkeypatch, tmp_path, shims)
    assert _main(tmp_path) == 0
    assert seen["argv"] == [str(shims / "pnpm.cmd"), "test"]
