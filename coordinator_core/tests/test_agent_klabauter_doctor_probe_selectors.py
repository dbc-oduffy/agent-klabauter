"""
coordinator_core.tests.test_agent_klabauter_doctor_probe_selectors — Tests for probe-selector flags.

Covers the selector surface of bin/agent-klabauter-doctor-probe.py:
  --triage         returns exactly the manifest's triage=true probe ids
  --cluster NAME   returns cluster-member probes (registry|install|dispatch)
  --probe <id>     returns exactly one probe by manifest id
  --required-only  narrows to manifest ids with required=true; intersects with a
                    selector or narrows the default run; never writes the sentinel
  default          returns every manifest probe
  --step-zero      emits one NDJSON line per manifest probe; exits 0 or 1 (depends on probe outcomes)
  invalid --probe  exits nonzero (exit 2)
  --triage + --step-zero  argparse mutual-exclusion → exits nonzero

The roster and its triage partition are DERIVED from bin/doctor-probes.toml, never
restated here — see _manifest_probes()'s negative spec for why.

DELETED from code AND manifest (no entries, no stubs):
  agent-klabauter.core.uds.ping, agent-klabauter.shim.handshake, agent-klabauter.shim.harness_env,
  agent-klabauter.uds.socket_dir, agent-klabauter.health.mcp_exposed, agent-klabauter.coverage.seam
  (K-001, 2026-08-16, see state/kill-ledger.md — its sole referent,
  coordinator_core/ops/coverage_gate.py::run_coverage_gate, was removed)

Manifest clusters post-C5: registry, install, dispatch
  (ipc and coordinator clusters are gone — their probes were deleted)

Also covers the tomllib-absent / Python-version gate:
  _python_version_broken_envelope()  returns a valid schema_version 1 BROKEN envelope
  main() with _TOMLLIB_AVAILABLE=False  returns 1 and emits parseable JSON to stdout

All subprocess tests invoke the probe script as a subprocess (same invocation path as the
installer and bin/agent-klabauter-doctor-probe.py's direct CLI invocation) for integration-level
fidelity.

Spec backlink: pln-rebuild-agent-klabauter-doctor-as-a-pro-f6bd22 § C6
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

import pytest

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"

_MANIFEST = _REPO_ROOT / "bin" / "doctor-probes.toml"


def _manifest_probes() -> list[dict]:
    import tomllib

    with _MANIFEST.open("rb") as fh:
        return tomllib.load(fh).get("probe", [])


_IMPLEMENTED_IDS = frozenset(p["id"] for p in _manifest_probes())

_TRIAGE_IDS = frozenset(p["id"] for p in _manifest_probes() if p.get("triage") is True)


_CLI_TIMEOUT_SECS = 180


def _run(*args: str) -> subprocess.CompletedProcess:
    """Run bin/agent-klabauter-doctor-probe.py with the given args; AGENT_KLABAUTER_ROOT set to repo root."""
    env = dict(os.environ)
    env["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
    return subprocess.run(
        [sys.executable, str(_BIN_PROBE), *args],
        capture_output=True,
        text=True,
        timeout=_CLI_TIMEOUT_SECS,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class TestDoctorProbeSelectors:

    def test_selector_triage_returns_exactly_the_triage_flagged_ids(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--triage")

        assert result.returncode == 0, (
            f"--triage exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        assert probe_ids == _TRIAGE_IDS, (
            f"Expected exactly {_TRIAGE_IDS!r}, got {probe_ids!r}"
        )

    def test_selector_cluster_registry_returns_registry_probes(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "registry")

        assert result.returncode == 0, (
            f"--cluster registry exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        expected_registry = {"agent-klabauter.root.resolve", "agent-klabauter.registry.key"}
        assert expected_registry <= probe_ids, (
            f"Missing registry probes: {expected_registry - probe_ids}"
        )

        non_registry = {"agent-klabauter.core.import",
                        "agent-klabauter.resident.debris", "agent-klabauter.worktree.bloat",
                        "agent-klabauter.version.sanity", "agent-klabauter.invoke.smoke",
                        "agent-klabauter.schema.vendor_drift"}
        for pid in probe_ids:
            assert pid not in non_registry, (
                f"Non-registry probe {pid!r} appeared in --cluster registry output"
            )

    def test_selector_cluster_install_returns_install_probes(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "install")

        assert result.returncode == 0, (
            f"--cluster install exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        expected_install = {
            "agent-klabauter.core.import",
            "agent-klabauter.resident.debris",
            "agent-klabauter.worktree.bloat",
            "agent-klabauter.version.sanity",
            "agent-klabauter.strategic.draft_staleness",
            "agent-klabauter.schema.vendor_drift",
        }
        assert expected_install <= probe_ids, (
            f"Missing install probes: {expected_install - probe_ids}"
        )

        non_install = {"agent-klabauter.root.resolve", "agent-klabauter.registry.key", "agent-klabauter.invoke.smoke"}
        for pid in probe_ids:
            assert pid not in non_install, (
                f"Non-install probe {pid!r} appeared in --cluster install output"
            )

    def test_selector_cluster_dispatch_returns_dispatch_probes(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "dispatch")

        assert result.returncode == 0, (
            f"--cluster dispatch exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        assert "agent-klabauter.invoke.smoke" in probe_ids, (
            "agent-klabauter.invoke.smoke must appear in --cluster dispatch output"
        )

        non_dispatch = {
            "agent-klabauter.root.resolve",
            "agent-klabauter.registry.key",
            "agent-klabauter.core.import",
            "agent-klabauter.resident.debris",
            "agent-klabauter.worktree.bloat",
            "agent-klabauter.version.sanity",
            "agent-klabauter.strategic.draft_staleness",
            "agent-klabauter.schema.vendor_drift",
        }
        for pid in probe_ids:
            assert pid not in non_dispatch, (
                f"Non-dispatch probe {pid!r} appeared in --cluster dispatch output"
            )

    def test_selector_probe_single_id_returns_exactly_one(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.core.import")

        assert result.returncode == 0, (
            f"--probe agent-klabauter.core.import exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = [p["probe"] for p in envelope["probes"]]

        assert len(probe_ids) == 1, (
            f"Expected exactly 1 probe for --probe selector, got {len(probe_ids)}: {probe_ids}"
        )
        assert probe_ids[0] == "agent-klabauter.core.import", (
            f"Expected agent-klabauter.core.import, got {probe_ids[0]!r}"
        )

    def test_selector_default_returns_every_manifest_probe(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0, (
            f"Default mode exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        assert probe_ids == _IMPLEMENTED_IDS, (
            f"Probe set mismatch in default output: "
            f"missing={_IMPLEMENTED_IDS - probe_ids!r}, "
            f"unexpected={probe_ids - _IMPLEMENTED_IDS!r}"
        )

    def test_selector_invalid_probe_id_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "bogus.id")

        assert result.returncode == 2, (
            f"Expected exit 2 (argparse/manifest rejection) for unknown --probe id, "
            f"got {result.returncode}"
        )

    def test_selector_invalid_cluster_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "unknown_cluster_xyz")

        assert result.returncode == 2, (
            f"Expected exit 2 (argparse/manifest rejection) for unknown --cluster, "
            f"got {result.returncode}"
        )

    def test_selector_deleted_cluster_ipc_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "ipc")

        assert result.returncode == 2, (
            f"Expected exit 2 (argparse/manifest rejection) for deleted --cluster ipc "
            f"(no ipc cluster in manifest post-C5), got {result.returncode}"
        )

    def test_selector_deleted_cluster_coordinator_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "coordinator")

        assert result.returncode == 2, (
            f"Expected exit 2 (argparse/manifest rejection) for deleted --cluster coordinator "
            f"(no coordinator cluster in manifest post-C5), got {result.returncode}"
        )

    def test_selector_triage_and_step_zero_together_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--triage", "--step-zero")

        assert result.returncode != 0, (
            "Expected non-zero exit when --triage and --step-zero are combined (mutually exclusive)"
        )

    def test_selector_step_zero_emits_one_ndjson_line_per_probe(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--step-zero")

        assert result.returncode in {0, 1}, (
            f"--step-zero must exit 0 or 1, got {result.returncode}; "
            f"stderr: {result.stderr[:300]}"
        )

        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        assert len(lines) == len(_IMPLEMENTED_IDS), (
            f"--step-zero must emit exactly one NDJSON line per manifest probe "
            f"({len(_IMPLEMENTED_IDS)}), got {len(lines)}:\n"
            + "\n".join(lines[: len(_IMPLEMENTED_IDS) + 1])
        )

        for i, line in enumerate(lines):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                pytest.fail(f"Line {i} is not valid JSON: {exc!r}; line: {line!r}")
            for key in ("name", "status", "severity", "detail", "remediation"):
                assert key in obj, f"Step-zero line {i} missing key {key!r}: {obj}"


    def test_enriched_fields_present_in_default_output(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0, (
            f"Default mode exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        for row in envelope["probes"]:
            pid = row.get("probe", "<unknown>")
            assert "required" in row, f"Probe {pid!r} missing 'required' field"
            assert "skipped" in row, f"Probe {pid!r} missing 'skipped' field"
            assert "cluster" in row, f"Probe {pid!r} missing 'cluster' field"

    def test_enriched_cluster_field_matches_manifest(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_map = {p["probe"]: p for p in envelope["probes"]}

        expected_clusters = {
            "agent-klabauter.root.resolve":    "registry",
            "agent-klabauter.registry.key":    "registry",
            "agent-klabauter.core.import":     "install",
            "agent-klabauter.resident.debris": "install",
            "agent-klabauter.version.sanity":  "install",
            "agent-klabauter.invoke.smoke":    "dispatch",
        }
        for pid, expected_cluster in expected_clusters.items():
            if pid in probe_map:
                actual = probe_map[pid].get("cluster")
                assert actual == expected_cluster, (
                    f"Probe {pid!r} cluster: expected {expected_cluster!r}, got {actual!r}"
                )


    def test_resident_debris_probe_selector(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.resident.debris")

        assert result.returncode == 0, (
            f"--probe agent-klabauter.resident.debris exited {result.returncode}; "
            f"stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = [p["probe"] for p in envelope["probes"]]
        assert len(probe_ids) == 1, (
            f"Expected exactly 1 probe, got {probe_ids}"
        )
        assert probe_ids[0] == "agent-klabauter.resident.debris"

    def test_resident_debris_in_triage(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--triage")

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}
        assert "agent-klabauter.resident.debris" in probe_ids, (
            "agent-klabauter.resident.debris has triage=true and must appear in --triage output"
        )

    def test_resident_debris_status_never_degraded_on_healthy_repo(self) -> None:
        """agent-klabauter.resident.debris emits PASS or INFO in default output, NEVER DEGRADED.

        On this development repo (AGENT_KLABAUTER_ROOT set to repo root), the probe either
        finds no debris (→ PASS) or finds stale debris (→ INFO).  It must never
        emit DEGRADED — debris is harmless-but-stale per DR-215 negative-spec.
        """
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_map = {p["probe"]: p for p in envelope["probes"]}

        if "agent-klabauter.resident.debris" not in probe_map:
            pytest.skip("agent-klabauter.resident.debris not in default output")

        status = probe_map["agent-klabauter.resident.debris"]["status"]
        assert status in {"PASS", "INFO"}, (
            f"agent-klabauter.resident.debris emitted {status!r}; must be PASS or INFO, never DEGRADED. "
            "Debris is harmless-but-stale post-DR-215 (no running process attaches to it)."
        )
        assert status != "DEGRADED", (
            "agent-klabauter.resident.debris must NEVER emit DEGRADED — "
            "debris is an INFO advisory, not a genuine hard failure"
        )

    def test_version_sanity_probe_selector(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.version.sanity")

        assert result.returncode == 0, (
            f"--probe agent-klabauter.version.sanity exited {result.returncode}; "
            f"stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = [p["probe"] for p in envelope["probes"]]
        assert len(probe_ids) == 1, (
            f"Expected exactly 1 probe, got {probe_ids}"
        )
        assert probe_ids[0] == "agent-klabauter.version.sanity"

    def test_version_sanity_in_triage(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--triage")

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}
        assert "agent-klabauter.version.sanity" in probe_ids, (
            "agent-klabauter.version.sanity has triage=true and must appear in --triage output"
        )

    def test_invoke_smoke_probe_selector(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.invoke.smoke")

        assert result.returncode == 0, (
            f"--probe agent-klabauter.invoke.smoke exited {result.returncode}; "
            f"stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = [p["probe"] for p in envelope["probes"]]
        assert len(probe_ids) == 1, (
            f"Expected exactly 1 probe, got {probe_ids}"
        )
        assert probe_ids[0] == "agent-klabauter.invoke.smoke"

    def test_invoke_smoke_is_optional(self) -> None:
        """agent-klabauter.invoke.smoke carries required=False (OPTIONAL probe)."""
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_map = {p["probe"]: p for p in envelope["probes"]}

        if "agent-klabauter.invoke.smoke" not in probe_map:
            pytest.skip("agent-klabauter.invoke.smoke not in default output")

        assert probe_map["agent-klabauter.invoke.smoke"]["required"] is False, (
            "agent-klabauter.invoke.smoke must be required=False (OPTIONAL probe — "
            "a purely-static run must not be held to BROKEN on this probe alone)"
        )

    def test_invoke_smoke_in_triage(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--triage")

        assert result.returncode == 0
        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}
        assert "agent-klabauter.invoke.smoke" in probe_ids, (
            "agent-klabauter.invoke.smoke has triage=true and must appear in --triage output"
        )

    def test_invoke_smoke_result_emits_parseable_envelope(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.invoke.smoke")

        assert result.returncode in {0, 1}, (
            f"--probe agent-klabauter.invoke.smoke must exit 0 or 1, got {result.returncode}; "
            f"stderr: {result.stderr[:300]}"
        )

        envelope = json.loads(result.stdout)
        assert envelope["schema_version"] == 1, "Envelope must carry schema_version=1"
        probes = envelope.get("probes", [])
        assert len(probes) == 1, f"Expected 1 probe row, got {len(probes)}"
        row = probes[0]
        assert row["probe"] == "agent-klabauter.invoke.smoke"
        assert row["status"] in {"PASS", "BROKEN", "INFO", "SKIP"}, (
            f"invoke.smoke status must be one of PASS/BROKEN/INFO/SKIP, got {row['status']!r}; "
            "it must NEVER produce a bare crash"
        )


    def test_deleted_probe_shim_handshake_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.shim.handshake")

        assert result.returncode == 2, (
            f"agent-klabauter.shim.handshake was deleted under DR-215; "
            f"expected exit 2 (argparse/manifest rejection), got {result.returncode}"
        )

    def test_deleted_probe_shim_harness_env_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.shim.harness_env")

        assert result.returncode == 2, (
            f"agent-klabauter.shim.harness_env was deleted under DR-215; "
            f"expected exit 2 (argparse/manifest rejection), got {result.returncode}"
        )

    def test_deleted_probe_uds_ping_exits_nonzero(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--probe", "agent-klabauter.core.uds.ping")

        assert result.returncode == 2, (
            f"agent-klabauter.core.uds.ping was deleted under DR-215; "
            f"expected exit 2 (argparse/manifest rejection), got {result.returncode}"
        )


# Manifest ids with required=true, derived (never hardcoded) — same negative
# spec as _IMPLEMENTED_IDS/_TRIAGE_IDS above.
_REQUIRED_IDS = frozenset(p["id"] for p in _manifest_probes() if p.get("required", True))


class TestRequiredOnlySelector:

    def test_step_zero_required_only_emits_exactly_the_required_ids(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--step-zero", "--required-only")

        assert result.returncode in {0, 1}, (
            f"--step-zero --required-only must exit 0 or 1, got {result.returncode}; "
            f"stderr: {result.stderr[:300]}"
        )

        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        emitted_ids = {json.loads(ln)["name"] for ln in lines}
        assert emitted_ids == _REQUIRED_IDS, (
            f"Expected exactly {_REQUIRED_IDS!r}, got {emitted_ids!r}"
        )

    def test_required_only_selection_runs_no_other_probe_body(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        captured: dict[str, object] = {}
        real_run_probes = mod.run_probes

        def _spy(*args, **kwargs):
            captured["selected"] = kwargs.get("selected")
            return real_run_probes(*args, **kwargs)

        mod.run_probes = _spy

        old_argv = sys.argv
        old_stdout = sys.stdout
        sys.argv = ["agent-klabauter-doctor-probe", "--step-zero", "--required-only"]
        sys.stdout = io.StringIO()
        env_backup = os.environ.get("COORDINATOR_ENGINE_ROOT")
        os.environ["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
        try:
            mod.main()
        except SystemExit:
            pass
        finally:
            sys.stdout = old_stdout
            sys.argv = old_argv
            mod.run_probes = real_run_probes
            if env_backup is None:
                os.environ.pop("COORDINATOR_ENGINE_ROOT", None)
            else:
                os.environ["COORDINATOR_ENGINE_ROOT"] = env_backup

        assert captured.get("selected") == set(_REQUIRED_IDS), (
            f"run_probes was called with selected={captured.get('selected')!r}, "
            f"expected exactly {_REQUIRED_IDS!r}"
        )

    def test_required_only_alone_writes_no_sentinel(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        sentinel_calls = {"n": 0}
        real_write = mod._write_doctor_sentinel

        def _spy(*args, **kwargs):
            sentinel_calls["n"] += 1
            return real_write(*args, **kwargs)

        mod._write_doctor_sentinel = _spy

        old_argv = sys.argv
        old_stdout = sys.stdout
        sys.argv = ["agent-klabauter-doctor-probe", "--required-only"]
        sys.stdout = io.StringIO()
        env_backup = os.environ.get("COORDINATOR_ENGINE_ROOT")
        os.environ["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
        try:
            mod.main()
        except SystemExit:
            pass
        finally:
            sys.stdout = old_stdout
            sys.argv = old_argv
            mod._write_doctor_sentinel = real_write
            if env_backup is None:
                os.environ.pop("COORDINATOR_ENGINE_ROOT", None)
            else:
                os.environ["COORDINATOR_ENGINE_ROOT"] = env_backup

        assert sentinel_calls["n"] == 0, (
            "--required-only (no --step-zero) must not write the doctor sentinel; "
            f"_write_doctor_sentinel was called {sentinel_calls['n']} time(s)"
        )

    def test_required_only_with_triage_also_writes_no_sentinel(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        sentinel_calls = {"n": 0}
        real_write = mod._write_doctor_sentinel

        def _spy(*args, **kwargs):
            sentinel_calls["n"] += 1
            return real_write(*args, **kwargs)

        mod._write_doctor_sentinel = _spy

        old_argv = sys.argv
        old_stdout = sys.stdout
        sys.argv = ["agent-klabauter-doctor-probe", "--triage", "--required-only"]
        sys.stdout = io.StringIO()
        env_backup = os.environ.get("COORDINATOR_ENGINE_ROOT")
        os.environ["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
        try:
            mod.main()
        except SystemExit:
            pass
        finally:
            sys.stdout = old_stdout
            sys.argv = old_argv
            mod._write_doctor_sentinel = real_write
            if env_backup is None:
                os.environ.pop("COORDINATOR_ENGINE_ROOT", None)
            else:
                os.environ["COORDINATOR_ENGINE_ROOT"] = env_backup

        assert sentinel_calls["n"] == 0, (
            "--required-only --triage must not write the doctor sentinel; "
            f"_write_doctor_sentinel was called {sentinel_calls['n']} time(s)"
        )

    def test_step_zero_without_flag_behaves_byte_for_byte_as_today(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--step-zero")

        assert result.returncode in {0, 1}
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        emitted_ids = {json.loads(ln)["name"] for ln in lines}
        assert emitted_ids == _IMPLEMENTED_IDS, (
            f"--step-zero without --required-only must still emit every manifest id; "
            f"missing={_IMPLEMENTED_IDS - emitted_ids!r}, unexpected={emitted_ids - _IMPLEMENTED_IDS!r}"
        )

    def test_required_only_intersects_with_cluster_selector(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "install", "--required-only")

        assert result.returncode == 0, (
            f"--cluster install --required-only exited {result.returncode}; "
            f"stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}
        install_required = {
            p["id"] for p in _manifest_probes()
            if p.get("cluster") == "install" and p.get("required", True)
        }
        assert probe_ids == install_required, (
            f"Expected exactly the install cluster's required ids {install_required!r}, "
            f"got {probe_ids!r}"
        )


def _load_probe_module() -> Optional[ModuleType]:
    if not _BIN_PROBE.exists():
        return None
    _MODULE_KEY = "agent_klabauter_doctor_probe_unit"
    spec = importlib.util.spec_from_file_location(_MODULE_KEY, _BIN_PROBE)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_KEY] = mod
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception:
        sys.modules.pop(_MODULE_KEY, None)
        return None
    return mod


class TestPythonVersionBrokenEnvelope:

    def test_envelope_schema_version(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        assert envelope["schema_version"] == 1, (
            f"Expected schema_version 1, got {envelope.get('schema_version')!r}"
        )

    def test_envelope_overall_broken(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        assert envelope["overall"] == "BROKEN", (
            f"Expected overall 'BROKEN', got {envelope.get('overall')!r}"
        )

    def test_envelope_status_vocab_present(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        assert "status_vocab" in envelope
        assert "BROKEN" in envelope["status_vocab"]

    def test_envelope_single_probe_row(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        assert isinstance(envelope["probes"], list)
        assert len(envelope["probes"]) == 1, (
            f"Expected 1 probe row, got {len(envelope['probes'])}"
        )

    def test_envelope_probe_id_is_python_version(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        probe = envelope["probes"][0]
        assert probe["probe"] == "agent-klabauter.python.version", (
            f"Expected probe id 'agent-klabauter.python.version', got {probe.get('probe')!r}"
        )

    def test_envelope_probe_status_broken(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        probe = envelope["probes"][0]
        assert probe["status"] == "BROKEN", (
            f"Expected probe status 'BROKEN', got {probe.get('status')!r}"
        )

    def test_envelope_probe_required_and_not_skipped(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        probe = envelope["probes"][0]
        assert probe["required"] is True, f"Expected required=True, got {probe.get('required')!r}"
        assert probe["skipped"] is False, f"Expected skipped=False, got {probe.get('skipped')!r}"

    def test_envelope_probe_cluster_install(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        probe = envelope["probes"][0]
        assert probe["cluster"] == "install", (
            f"Expected cluster 'install', got {probe.get('cluster')!r}"
        )

    def test_envelope_probe_remediation_nonempty(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        probe = envelope["probes"][0]
        assert isinstance(probe["remediation"], str) and len(probe["remediation"]) > 0, (
            f"Expected non-empty remediation string, got {probe.get('remediation')!r}"
        )

    def test_envelope_is_valid_json_serialisable(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        envelope = mod._python_version_broken_envelope()
        serialised = json.dumps(envelope, indent=2, default=str)
        parsed = json.loads(serialised)
        assert parsed["schema_version"] == 1
        assert parsed["overall"] == "BROKEN"

    def test_main_returns_1_when_tomllib_unavailable(self) -> None:
        """main() returns 1 and emits a parseable BROKEN envelope when _TOMLLIB_AVAILABLE is False."""
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        mod._TOMLLIB_AVAILABLE = False
        mod.tomllib = None

        old_argv = sys.argv
        old_stdout = sys.stdout
        sys.argv = ["agent-klabauter-doctor-probe"]
        sys.stdout = io.StringIO()
        try:
            result = mod.main()
        except SystemExit as exc:
            result = exc.code
        finally:
            captured = sys.stdout.getvalue()
            sys.stdout = old_stdout
            sys.argv = old_argv

        assert result == 1, f"Expected exit code 1 when tomllib unavailable, got {result!r}"
        assert captured.strip(), "Expected non-empty stdout when tomllib unavailable"

        envelope = json.loads(captured.strip())
        assert envelope["schema_version"] == 1
        assert envelope["overall"] == "BROKEN", (
            f"Expected envelope overall='BROKEN', got {envelope.get('overall')!r}"
        )
        assert envelope["probes"][0]["probe"] == "agent-klabauter.python.version"

    def test_main_step_zero_returns_1_when_tomllib_unavailable(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        mod._TOMLLIB_AVAILABLE = False
        # Also patch mod.tomllib to match the non-step-zero
        # variant; without this, real tomllib is still bound and step-zero code that calls
        # tomllib.loads() directly can succeed even though _TOMLLIB_AVAILABLE is False.
        mod.tomllib = None

        old_argv = sys.argv
        old_stdout = sys.stdout
        sys.argv = ["agent-klabauter-doctor-probe", "--step-zero"]
        sys.stdout = io.StringIO()
        try:
            result = mod.main()
        except SystemExit as exc:
            result = exc.code
        finally:
            captured = sys.stdout.getvalue()
            sys.stdout = old_stdout
            sys.argv = old_argv

        assert result == 1, f"Expected exit code 1 in --step-zero tomllib-absent path, got {result!r}"
        lines = [ln for ln in captured.strip().splitlines() if ln.strip()]
        assert len(lines) == 1, f"Expected exactly 1 NDJSON line, got {len(lines)}: {lines}"

        obj = json.loads(lines[0])
        for key in ("name", "status", "severity", "detail", "remediation"):
            assert key in obj, f"Step-zero NDJSON line missing key {key!r}: {obj}"
        assert obj["name"] == "agent-klabauter.python.version"
        assert obj["status"] == "fail"
        assert obj["severity"] == "hard"


class TestWarmRoundtripOptInFlag:

    def test_flag_defaults_off_and_no_connection_attempted(self) -> None:
        mod = _load_probe_module()
        if mod is None:
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")

        called = {"n": 0}

        class _FakeWarmClient:
            @staticmethod
            def try_warm_dispatch(msg):
                called["n"] += 1
                return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

        sys.modules["coordinator_core.warm.client"] = _FakeWarmClient()  # type: ignore[assignment]
        try:
            result = mod._run_probe_warm_roundtrip(_REPO_ROOT, False)
        finally:
            sys.modules.pop("coordinator_core.warm.client", None)

        assert called["n"] == 0, (
            "agent-klabauter.warm.roundtrip attempted a connection with include_live_roundtrip=False"
        )
        assert result.probe == "agent-klabauter.warm.roundtrip"
        assert result.skipped is True, (
            "Flag-absent path must report skipped=True (not an INFO stub) — "
            "see the probe's own docstring."
        )
        assert result.required is False

    def test_cluster_warm_without_flag_still_returns_a_skipped_row(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run("--cluster", "warm")

        assert result.returncode == 0, (
            f"--cluster warm exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_map = {p["probe"]: p for p in envelope["probes"]}

        assert "agent-klabauter.warm.roundtrip" in probe_map, (
            "agent-klabauter.warm.roundtrip must appear in --cluster warm output even without "
            "--include-live-roundtrip"
        )
        row = probe_map["agent-klabauter.warm.roundtrip"]
        assert row.get("skipped") is True, (
            f"agent-klabauter.warm.roundtrip without --include-live-roundtrip must report "
            f"skipped=True, got {row.get('skipped')!r}"
        )

    def test_selector_default_returns_every_manifest_probe_reconfirmed(self) -> None:
        if not _BIN_PROBE.exists():
            pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk")

        result = _run()

        assert result.returncode == 0, (
            f"Default mode exited {result.returncode}; stderr: {result.stderr[:400]}"
        )

        envelope = json.loads(result.stdout)
        probe_ids = {p["probe"] for p in envelope["probes"]}

        assert "agent-klabauter.warm.roundtrip" in _IMPLEMENTED_IDS, (
            "agent-klabauter.warm.roundtrip must be declared in bin/doctor-probes.toml"
        )
        assert probe_ids == _IMPLEMENTED_IDS, (
            f"Probe set mismatch in default output: "
            f"missing={_IMPLEMENTED_IDS - probe_ids!r}, "
            f"unexpected={probe_ids - _IMPLEMENTED_IDS!r}"
        )
