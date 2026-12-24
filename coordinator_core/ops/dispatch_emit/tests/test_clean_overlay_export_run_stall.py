"""`--export-run` is bounded by silence, never by a flat wall (example-game-repo 2da5dc needed ~660s against a 120s cap)."""

from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.spawns_process]


def _route_export(monkeypatch, tmp_path: Path) -> None:
    @contextmanager
    def fake_export(root, run_id, paths, leg=None, argv=(), overrides=None):
        yield tmp_path

    monkeypatch.setattr(cov, "clean_export", fake_export)
    monkeypatch.setattr(cov, "_mirror_env", lambda env, dest: env)


def test_a_chatty_command_outlives_the_old_flat_cap(monkeypatch, tmp_path: Path) -> None:
    _route_export(monkeypatch, tmp_path)
    monkeypatch.setattr(cov, "TEST_TIMEOUT_S", 1)
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 1)
    monkeypatch.setenv(cov.EXPORT_RUN_STALL_ENV, "1")
    chatty = "import time\nfor _ in range(8):\n    print('.', flush=True); time.sleep(0.3)\n"
    done = cov.run_in_export(tmp_path, "r", [], [sys.executable, "-c", chatty])
    assert done.returncode == 0 and done.stdout.count(".") == 8


def test_a_silent_command_is_stopped_as_a_stall(monkeypatch, tmp_path: Path) -> None:
    _route_export(monkeypatch, tmp_path)
    monkeypatch.setattr(cov, "PYTEST_STARTUP_S", 1)
    monkeypatch.setenv(cov.EXPORT_RUN_STALL_ENV, "1")
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        cov.run_in_export(tmp_path, "r", [], [sys.executable, "-c", "import time; time.sleep(30)"])
    assert "stalled" in str(exc.value)


@pytest.mark.parametrize("raw, want", [("", None), ("900", 900.0), ("0", None), ("-5", None), ("x", None)])
def test_the_stall_window_override(monkeypatch, raw: str, want) -> None:
    monkeypatch.setenv(cov.EXPORT_RUN_STALL_ENV, raw)
    assert cov.export_run_stall_s() == (float(cov.PYTEST_STALL_S) if want is None else want)


def _own_delta_refusal(monkeypatch, cause: str) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    def refuse(*_args, **_kwargs):
        raise cov.CoTenantDependency("pkg/mine.py", "pkg/peer.py", "peer_only", "absent at HEAD", module="pkg.peer", missing="symbol")

    monkeypatch.setattr(cov, "_with_importers", refuse)
    monkeypatch.setattr(cov, "own_paths_missing", lambda root, dest, run_id: [])
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: (list(paths), {}))
    monkeypatch.setattr(cov, "run_in_export", refuse)
    monkeypatch.setattr(co_tenant_owner, "resolve", lambda root, run_id, exc: {"cause": cause, "owner": None})


@pytest.mark.parametrize("cause, want", [("co_tenant_dependency", "co_tenant_dependency"), ("own_delta", "own_delta_missing")])
def test_the_export_run_leg_prints_own_delta_missing_for_an_own_path(monkeypatch, tmp_path: Path, capsys, cause, want) -> None:
    _own_delta_refusal(monkeypatch, cause)
    record = cov.measured_rev_record_path(tmp_path, "r")
    record.parent.mkdir(parents=True)
    record.write_text('{"paths": ["pkg/mine.py"]}', encoding="utf-8")

    code = cov.main(["--export-run", "--run-id", "r", "--repo-root", str(tmp_path), "--", sys.executable, "-c", "pass"])

    err = capsys.readouterr().err
    assert code == 2
    assert err.startswith(want) and (cov.CO_TENANT_LINE in err) == (want == "co_tenant_dependency")


@pytest.mark.parametrize("cause, want", [("co_tenant_dependency", "co_tenant_dependency"), ("own_delta", "own_delta_missing")])
def test_the_overlay_verdict_maps_an_own_delta_cause_to_own_delta_missing(monkeypatch, tmp_path: Path, cause, want) -> None:
    _own_delta_refusal(monkeypatch, cause)

    verdict = cov.verify(tmp_path, "r", "0" * 40, ["tests/test_mine.py"], touched=["pkg/mine.py"])

    assert verdict.verdict == "inconclusive" and verdict.cause == want
    assert verdict.detail.startswith("own_delta_missing") == (want == "own_delta_missing")
