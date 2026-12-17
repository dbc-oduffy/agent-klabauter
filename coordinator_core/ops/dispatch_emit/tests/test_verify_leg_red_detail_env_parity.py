"""The Verify leg's overlay-verdict.json records each red's exception and assertion tail, the leg's environment
against the host's, and whether a clean-export rerun of the failing ids reproduces the red."""

from __future__ import annotations

import json

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SEED = "t/test_seed_red.py"
_ISOLATION_ONLY_PIN = run_scratch.SCRATCH_PIN_ENV


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.delenv(_ISOLATION_ONLY_PIN, raising=False)


def _run_main(tmp_path, source: str, run: str) -> tuple:
    root, base = _repo(tmp_path)
    _write(root, SEED, source)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    head = _git(root, "rev-parse", "HEAD").strip()
    record = cov.measured_rev_record_path(root, run)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps({"sha": head, "base_sha": base, "paths": [SEED], "blobs": {SEED: "b"}}), encoding="utf-8",
    )
    code = cov.main(["--run-id", run, "--repo-root", str(root)])
    return code, json.loads(cov.verdict_path(root, run).read_text(encoding="utf-8"))


def test_an_assertion_red_records_its_node_exception_and_tail_and_the_leg_env(tmp_path):
    code, sidecar = _run_main(tmp_path, "def test_bad():\n    assert 1 == 2\n", "warp-2026-12-15-redd-abc123")

    assert code == 1 and sidecar["verdict"] == "red"
    (entry,) = sidecar["red_details"]
    assert entry["node_id"] == sidecar["failing_ids"][0] and entry["node_id"].endswith("test_bad")
    assert entry["exception_type"] == "AssertionError"
    assert "assert 1 == 2" in entry["tail"]
    assert {"interpreter", "cwd", "basetemp", "env_delta", "plugins"} <= set(sidecar["leg_env"])
    assert isinstance(sidecar["env_mismatch"], list)
    assert not [
        line for line in sidecar["env_mismatch"]
        if line.startswith("env ") and line.split()[1].rstrip(":") not in cov.ISOLATION_KEYS
    ]
    assert sidecar["red_class"] == "product"


def test_a_red_that_passes_on_the_clean_export_is_environment_divergent(tmp_path):
    source = (
        "import os\n\n\ndef test_leg_only_env():\n"
        f"    assert os.environ.get({_ISOLATION_ONLY_PIN!r}) is None\n"
    )

    code, sidecar = _run_main(tmp_path, source, "warp-2026-12-15-redd-def456")

    assert code == 1 and sidecar["verdict"] == "red"
    assert sidecar["red_class"] == "environment_divergent"
    assert "red_class=environment_divergent" in sidecar["detail"]
    assert _ISOLATION_ONLY_PIN in sidecar["leg_env"]["env_delta"]["added"]
    assert not any(_ISOLATION_ONLY_PIN in line for line in sidecar["env_mismatch"])


def test_a_green_verdict_carries_the_leg_env_without_red_fields(tmp_path):
    code, sidecar = _run_main(tmp_path, "def test_ok():\n    assert True\n", "warp-2026-12-15-redd-0a1b2c")

    assert code == 0 and sidecar["verdict"] == "green"
    assert "leg_env" in sidecar and "env_mismatch" in sidecar
    assert "red_details" not in sidecar and "red_class" not in sidecar


def test_host_parity_restores_a_stray_key_and_keeps_an_isolation_key(monkeypatch):
    monkeypatch.setenv("HOST_ONLY_PARITY_KEY", "host")
    monkeypatch.delenv("LEG_ONLY_PARITY_KEY", raising=False)
    leg = {
        **cov.os.environ, "HOST_ONLY_PARITY_KEY": "changed", "LEG_ONLY_PARITY_KEY": "x",
        "PYTHONDONTWRITEBYTECODE": "1", _ISOLATION_ONLY_PIN: "pin",
    }

    out = cov._host_parity(leg)

    assert out["HOST_ONLY_PARITY_KEY"] == "host"
    assert "LEG_ONLY_PARITY_KEY" not in out
    assert out["PYTHONDONTWRITEBYTECODE"] == "1" and out[_ISOLATION_ONLY_PIN] == "pin"


def test_naming_peer_owners_keeps_the_red_detail_fields():
    outcome = cov.OverlayVerdict(
        "red", "d", ("s",), failing=("a::t",), red_details=({"node_id": "a::t"},), leg_env={"interpreter": "py"},
        env_mismatch=("x",), red_class="product",
    )

    out = cov.name_peer_owners(outcome, {"peer_hunks": {"p": {"split": True, "owner": "r", "lines": "1"}}})

    assert out.red_details == outcome.red_details and out.leg_env == outcome.leg_env
    assert out.env_mismatch == ("x",) and out.red_class == "product"


def test_a_rerun_that_ends_without_a_verdict_is_unclassified(tmp_path, monkeypatch):
    import subprocess

    outcome = cov.OverlayVerdict("red", "d", ("s",), failing=("a::t",))
    monkeypatch.setattr(cov, "_gate_python", lambda root: "py")
    monkeypatch.setattr(cov, "own_delta", lambda *a: ([], {}))
    monkeypatch.setattr(
        cov, "run_in_export", lambda *a, **k: subprocess.CompletedProcess(a[3], 4, "", "usage error"),
    )

    out = cov.classify_red_verdict(tmp_path, "run1", outcome, [])

    assert out.red_class == "unclassified" and "pytest exit 4" in out.detail
    green = cov.OverlayVerdict("green", "ok", ("s",))
    assert cov.classify_red_verdict(tmp_path, "run1", green, []) is green
