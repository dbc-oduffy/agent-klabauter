"""
bin.tests.test_agent_klabauter_doctor_c14_probes — Unit tests for the C14 Windows-portability
probes added to bin/agent-klabauter-doctor-probe.py.

Covers two probes introduced in C14, exercising healthy + fault paths via direct
function calls (no subprocess) — loads bin/agent-klabauter-doctor-probe.py as a module
via importlib for fast, isolated, monkeypatched execution.

Probes under test:
  agent-klabauter.root.pointer   — agent-klabauter-live-root pointer file present at
                          <settings-home>/machine-local/.agent-klabauter-live-root and matches the
                          resolved AGENT_KLABAUTER_ROOT; DEGRADED (not hard FAIL) on absence/mismatch.
  agent-klabauter.invoke.latency — measures a single coordinator_core.invoke round-trip as PROCESS
                          TIME (never wall clock) against a 500 ms brightline budget;
                          DEGRADED (not BROKEN) over budget or on timeout.

Also covers the C4 "Question the sink cannot answer:" sentinel — every retained probe
in _IMPLEMENTED_IDS must carry the literal heading in its own docstring, so Clause B of
pln-2026-08-27-the-undeclared-harness-and-the-redundant-probes's exit criterion is
machine-checkable rather than a grep-for-a-phrase-nobody-commits-to.

Probe-authoring invariant (per state/lessons/2026-07-04-a-diagnostic-must-always-emit-a-parseabl.yaml):
  Every probe must emit a parseable _ProbeResult on ALL paths — including its own
  bootstrap failure.  A bare exception or empty result is the exact failure the doctor
  exists to prevent.  Tests assert this invariant explicitly on fault paths.

Spec backlink: pln-agent-klabauter-windows-portability-a48fac § C14
"""

from __future__ import annotations

import ast
import importlib.util
import subprocess as _subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

import pytest

pytestmark = pytest.mark.complete

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"


def _load_probe_module() -> Optional[ModuleType]:
    """Import bin/agent-klabauter-doctor-probe.py as a fresh module via importlib.

    Returns None if loading fails (caller should pytest.skip).
    Each call produces a fresh module instance — safe to monkeypatch in isolation.

    The module is registered in sys.modules under a unique key before exec so
    that Python's dataclass annotation-resolution path (sys.modules[cls.__module__])
    finds a valid namespace on Python 3.14+.
    """
    if not _BIN_PROBE.exists():
        return None
    _KEY = "agent_klabauter_doctor_probe_c14_probes_unit"
    spec = importlib.util.spec_from_file_location(_KEY, _BIN_PROBE)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    # Register BEFORE exec_module so dataclass __module__ lookups succeed.
    sys.modules[_KEY] = mod
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception:
        sys.modules.pop(_KEY, None)
        return None
    return mod


def _require_module() -> ModuleType:
    mod = _load_probe_module()
    if mod is None:
        pytest.skip("bin/agent-klabauter-doctor-probe.py not on disk or not importable")
    return mod  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_parseable_probe_result(r: object) -> bool:
    """Return True iff r is a _ProbeResult with the required fields populated."""
    return (
        hasattr(r, "probe")
        and hasattr(r, "status")
        and hasattr(r, "detail")
        and hasattr(r, "remediation")
        and isinstance(r.probe, str) and len(r.probe) > 0  # type: ignore[union-attr]
        and isinstance(r.status, str) and len(r.status) > 0  # type: ignore[union-attr]
    )


# ---------------------------------------------------------------------------
# agent-klabauter.root.pointer tests
# ---------------------------------------------------------------------------


def _stamp_engine(root: Path) -> None:
    stamp = root / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("fixture\n", encoding="utf-8")


class TestRootPointerProbe:
    """_run_probe_root_pointer() — absent / matched / mismatched / None-root paths.

    Key invariant: absence or mismatch is DEGRADED (actionable, not hard FAIL) with
    required=False — never BROKEN except on the probe's own unexpected-exception path.
    """

    def test_pointer_absent_is_degraded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DEGRADED (not BROKEN) when the pointer file is absent.

        Points COORDINATOR_SETTINGS_HOME at an empty tmp_path so no real pointer
        on this machine leaks into the test.
        """
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        agent_klabauter_root = tmp_path / "agent-klabauter-checkout"
        agent_klabauter_root.mkdir()

        result = mod._run_probe_root_pointer(agent_klabauter_root)

        assert _is_parseable_probe_result(result), (
            "pointer-absent path must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED when pointer absent (actionable, not hard FAIL), "
            f"got {result.status!r}"
        )
        assert result.status != mod._BROKEN, (
            "agent-klabauter.root.pointer must not emit BROKEN for a merely-absent pointer"
        )
        assert result.required is False, (
            "agent-klabauter.root.pointer must carry required=False (WARN, not hard FAIL)"
        )
        assert isinstance(result.remediation, str) and len(result.remediation) > 0
        setup = Path(__file__).resolve().parents[2] / "scripts" / "setup.py"
        assert setup.is_file()
        assert f'"{setup}" --register-only' in result.remediation, (
            f"Remediation should name the cold-path-valid writer first, got: {result.remediation!r}"
        )

    def test_pointer_present_and_matches_is_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PASS when the pointer exists and its content matches the resolved root."""
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        agent_klabauter_root = tmp_path / "agent-klabauter-checkout"
        _stamp_engine(agent_klabauter_root)

        pointer_dir = tmp_path / "machine-local"
        pointer_dir.mkdir()
        (pointer_dir / ".agent-klabauter-root").write_text(str(agent_klabauter_root), encoding="utf-8")

        result = mod._run_probe_root_pointer(agent_klabauter_root)

        assert _is_parseable_probe_result(result)
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._PASS, (
            f"Expected PASS when pointer present and matches resolved root, "
            f"got {result.status!r}; detail: {result.detail!r}"
        )
        assert result.required is False

    def test_pointer_present_but_mismatched_is_degraded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DEGRADED (stale pointer) when content diverges from the resolved root."""
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        agent_klabauter_root = tmp_path / "agent-klabauter-checkout"
        _stamp_engine(agent_klabauter_root)
        other_root = tmp_path / "some-other-checkout"
        _stamp_engine(other_root)

        pointer_dir = tmp_path / "machine-local"
        pointer_dir.mkdir()
        (pointer_dir / ".agent-klabauter-root").write_text(str(other_root), encoding="utf-8")

        result = mod._run_probe_root_pointer(agent_klabauter_root)

        assert _is_parseable_probe_result(result), (
            "mismatched-pointer path must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED for a stale/mismatched pointer, got {result.status!r}"
        )
        assert str(other_root) in result.detail and str(agent_klabauter_root) in result.detail
        assert result.required is False

    def test_pointer_none_root_valid_existing_dir_is_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """agent_klabauter_root=None with a single-line pointer naming an existing dir -> PASS."""
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        cold_root = tmp_path / "cold-checkout"
        _stamp_engine(cold_root)

        pointer_dir = tmp_path / "machine-local"
        pointer_dir.mkdir()
        (pointer_dir / ".agent-klabauter-root").write_text(str(cold_root), encoding="utf-8")

        result = mod._run_probe_root_pointer(None)

        assert _is_parseable_probe_result(result), (
            "None agent_klabauter_root must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._PASS, (
            f"Expected PASS when the cold-box pointer names an existing directory, "
            f"got {result.status!r}; detail: {result.detail!r}"
        )
        assert result.required is False

    def test_pointer_none_root_missing_directory_is_degraded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """agent_klabauter_root=None with a pointer naming a non-existent directory -> DEGRADED."""
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        pointer_dir = tmp_path / "machine-local"
        pointer_dir.mkdir()
        missing = tmp_path / "missing-checkout"
        (pointer_dir / ".agent-klabauter-root").write_text(str(missing), encoding="utf-8")

        result = mod._run_probe_root_pointer(None)

        assert _is_parseable_probe_result(result), (
            "None agent_klabauter_root with an invalid pointer must produce a parseable "
            "_ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED when the cold-box pointer names a missing directory, "
            f"got {result.status!r}; detail: {result.detail!r}"
        )
        assert result.required is False
        setup = Path(__file__).resolve().parents[2] / "scripts" / "setup.py"
        assert f'"{setup}" --register-only' in result.remediation
        assert str(missing) in result.detail

    def test_pointer_none_root_absent_pointer_is_degraded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """agent_klabauter_root=None with no pointer file at all -> DEGRADED."""
        mod = _require_module()

        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))

        result = mod._run_probe_root_pointer(None)

        assert _is_parseable_probe_result(result), (
            "None agent_klabauter_root with no pointer must produce a parseable "
            "_ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.root.pointer"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED when no pointer exists at all, got {result.status!r}"
        )
        assert result.required is False

    def test_retired_pointer_is_ignored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = _require_module()
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
        root = tmp_path / "published-engine"
        _stamp_engine(root)
        pointer_dir = tmp_path / "machine-local"
        pointer_dir.mkdir()
        (pointer_dir / ".agent-klabauter-live-root").write_text(str(root), encoding="utf-8")

        result = mod._run_probe_root_pointer(None)

        assert result.status == mod._DEGRADED
        assert result.data == {
            "pointer_path": str(pointer_dir / ".agent-klabauter-root"),
            "present": False,
        }


# ---------------------------------------------------------------------------
# agent-klabauter.invoke.latency tests
# ---------------------------------------------------------------------------


class TestInvokeLatencyProbe:
    """_run_probe_invoke_latency() — under-budget / over-budget / timeout / None-root paths.

    Key invariant: over-budget and timeout are DEGRADED (WARN), never BROKEN, and the
    measurement is bounded (daemon thread + Thread.join(timeout=...)) so this probe
    can never hang the doctor.

    The probe measures via `coordinator_core.benchmarks.process_time
    .single_invocation_tree_process_time`, imported locally inside the probe function
    per call — so these tests monkeypatch that name on the real
    `coordinator_core.benchmarks.process_time` module (not `mod.subprocess`), which is
    picked up fresh by the probe's own local import each invocation.
    """

    @pytest.fixture
    def stamped_root(self, tmp_path: Path) -> Path:
        """A root the probe will actually measure against.

        Only a STAMPED engine root reaches the measurement arms (DR-331);
        `_REPO_ROOT` is a source clone whose dispatch is refused at the stamp
        gate, so pointing these cases there would time a refusal instead of a
        round-trip. Patching the predicate is not an option: `_require_module()`
        re-execs the probe file per call.
        """
        stamp = tmp_path / "coordinator_core" / "_engine_stamp"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("sha-published")
        return tmp_path

    @pytest.fixture
    def process_time_mod(self):
        from coordinator_core.benchmarks import process_time as ptm

        return ptm

    def test_smoke_and_latency_share_one_cold_ping_spawn(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """Both invoke probes in one doctor run answer from ONE cold ping spawn,
        and both keep their own probe id and result shape."""
        mod = _require_module()
        spawns: list[int] = []

        def _fake_measure(*a, **kw):
            spawns.append(1)
            return {
                "process_time_ms": 50.0, "wall_ms": 60.0, "procs": 1, "rc": 0,
                "k": 1, "stdout_path": kw.get("stdout_path"),
                "stderr_path": kw.get("stderr_path"),
            }

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _fake_measure
        )
        monkeypatch.setattr(
            mod.subprocess, "run",
            lambda *a, **kw: spawns.append(1),
        )

        mod._COLD_PING_MEMO.clear()
        latency = mod._run_probe_invoke_latency(stamped_root)
        smoke = mod._run_probe_invoke_smoke(stamped_root)

        assert len(spawns) == 1
        assert latency.probe == "agent-klabauter.invoke.latency"
        assert latency.status == mod._PASS
        assert smoke.probe == "agent-klabauter.invoke.smoke"
        assert smoke.required is False

    def test_latency_under_budget_is_pass(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """PASS when the (mocked) round-trip completes well under the process-time budget."""
        mod = _require_module()

        def _fake_measure(*a, **kw):
            return {
                "process_time_ms": 50.0,
                "wall_ms": 60.0,
                "procs": 1,
                "rc": 0,
                "k": 1,
                "stdout_path": kw.get("stdout_path"),
                "stderr_path": kw.get("stderr_path"),
            }

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _fake_measure
        )

        result = mod._run_probe_invoke_latency(stamped_root)

        assert _is_parseable_probe_result(result)
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.status == mod._PASS, (
            f"Expected PASS for a fast mocked round-trip, got {result.status!r}"
        )
        assert result.required is False
        assert result.data is not None
        assert result.data["timed_out"] is False
        assert result.data["budget_ms"] == mod._INVOKE_LATENCY_BUDGET_MS
        assert result.data["budget_ms"] == 500, (
            "agent-klabauter.invoke.latency must gate against the 500 ms brightline, not 2000 ms"
        )
        assert result.data["process_time_ms"] == 50.0
        assert "wall_ms" not in result.data, (
            "the gated data must not smuggle a wall-clock figure back in under a "
            "different key"
        )

    def test_latency_over_budget_is_degraded(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """DEGRADED (not BROKEN) when the measured process time exceeds the budget."""
        mod = _require_module()

        def _fake_measure(*a, **kw):
            return {
                "process_time_ms": mod._INVOKE_LATENCY_BUDGET_MS + 100.0,
                "wall_ms": mod._INVOKE_LATENCY_BUDGET_MS + 120.0,
                "procs": 1,
                "rc": 0,
                "k": 1,
                "stdout_path": None,
                "stderr_path": None,
            }

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _fake_measure
        )

        result = mod._run_probe_invoke_latency(stamped_root)

        assert _is_parseable_probe_result(result), (
            "over-budget path must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED when over budget, got {result.status!r}"
        )
        assert result.status != mod._BROKEN, (
            "agent-klabauter.invoke.latency must not emit BROKEN for a merely-slow round-trip"
        )
        assert result.required is False
        assert "agent-klabauter-live-root pointer" in result.remediation

    def test_latency_timeout_is_degraded_not_broken(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """DEGRADED (not BROKEN, not a hang) when the bounded measurement window elapses.

        A timeout IS the failure being detected — the probe must survive it and
        emit a DEGRADED verdict, never propagate the exception or hang itself.
        The bound is shrunk to keep the test fast; the fake measurement sleeps
        past it.
        """
        mod = _require_module()

        monkeypatch.setattr(mod, "_INVOKE_LATENCY_TIMEOUT_SECONDS", 0.1)

        def _hang_forever(*a, **kw):
            import time as _time

            _time.sleep(2.0)
            return {"process_time_ms": 1.0, "wall_ms": 1.0, "procs": 1, "rc": 0, "k": 1}

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _hang_forever
        )

        result = mod._run_probe_invoke_latency(stamped_root)

        assert _is_parseable_probe_result(result), (
            "a bounded-window timeout must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.status == mod._DEGRADED, (
            f"Expected DEGRADED on timeout (that IS the failure being detected), "
            f"got {result.status!r}"
        )
        assert result.required is False
        assert result.data is not None
        assert result.data["timed_out"] is True

    def test_latency_spawn_failure_emits_skip_not_crash(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """SKIP (not a crash) when the measurement primitive raises FileNotFoundError
        (interpreter absent)."""
        mod = _require_module()

        def _raise_fnf(*args, **kwargs):
            raise FileNotFoundError("no such interpreter")

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _raise_fnf
        )

        result = mod._run_probe_invoke_latency(stamped_root)

        assert _is_parseable_probe_result(result), (
            "spawn FileNotFoundError must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.skipped is True
        assert result.required is False
        assert result.status == mod._INFO

    def test_latency_unsupported_platform_emits_skip_not_crash(
        self, monkeypatch: pytest.MonkeyPatch, stamped_root: Path, process_time_mod
    ) -> None:
        """SKIP (not BROKEN, not DEGRADED) when process time measurement itself is
        unavailable on this platform (`NotImplementedError`) — an unmeasurable
        platform is not the same fact as a slow round-trip."""
        mod = _require_module()

        def _raise_ni(*args, **kwargs):
            raise NotImplementedError("no process-time primitive on this platform")

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _raise_ni
        )

        result = mod._run_probe_invoke_latency(stamped_root)

        assert _is_parseable_probe_result(result)
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.skipped is True
        assert result.required is False
        assert result.status == mod._INFO

    def test_latency_none_root_emits_skip(self) -> None:
        """SKIP (not a crash) when agent_klabauter_root is None."""
        mod = _require_module()

        result = mod._run_probe_invoke_latency(None)

        assert _is_parseable_probe_result(result), (
            "None agent_klabauter_root must produce a parseable _ProbeResult, not a crash"
        )
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.skipped is True
        assert result.required is False

    def test_latency_healthy_repo_emits_parseable_result(self) -> None:
        """Real (non-mocked) invocation on the healthy dev repo emits a parseable result.

        Status is PASS/DEGRADED/BROKEN depending on real machine timing/health — the
        test verifies the invariant (parseable, never a crash, never hangs the test
        run itself since the probe is timeout-guarded), not a specific verdict.
        """
        mod = _require_module()

        result = mod._run_probe_invoke_latency(_REPO_ROOT)

        assert _is_parseable_probe_result(result)
        assert result.probe == "agent-klabauter.invoke.latency"
        assert result.required is False
        assert result.status in {mod._PASS, mod._DEGRADED, mod._BROKEN, mod._INFO}


class TestInvokeLatencyDispatchRoot:
    """The latency probe measures the same tree the smoke probe dispatches
    from -- a refusal at the stamp gate times the refusal, not the round-trip
    this budget is about (DR-331, DR-326)."""

    def test_unstamped_clone_measures_the_published_mirror(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = _require_module()

        clone = tmp_path / "source-clone"
        clone.mkdir()
        mirror = tmp_path / "mirror"
        stamp = mirror / "coordinator_core" / "_engine_stamp"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("sha-published")

        from coordinator_core import engine_root as engine_root_mod

        monkeypatch.setattr(
            engine_root_mod, "published_engine_mirror_path", lambda: str(mirror)
        )

        from coordinator_core.benchmarks import process_time as process_time_mod

        cwds: list[object] = []

        def _capture(*a, **kw):
            cwds.append(kw.get("cwd"))
            return {
                "process_time_ms": 50.0,
                "wall_ms": 60.0,
                "procs": 1,
                "rc": 0,
                "k": 1,
                "stdout_path": kw.get("stdout_path"),
                "stderr_path": kw.get("stderr_path"),
            }

        monkeypatch.setattr(
            process_time_mod, "single_invocation_tree_process_time", _capture
        )

        result = mod._run_probe_invoke_latency(clone)

        assert result.status == mod._PASS
        assert cwds == [str(mirror)]
        assert result.data["dispatch_root"] == str(mirror)

    def test_no_stamped_root_anywhere_is_inconclusive_without_spawning(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = _require_module()

        from coordinator_core import engine_root as engine_root_mod

        monkeypatch.setattr(
            engine_root_mod, "published_engine_mirror_path", lambda: None
        )

        spawned: list[object] = []
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **kw: spawned.append(a))

        result = mod._run_probe_invoke_latency(tmp_path)

        assert _is_parseable_probe_result(result)
        assert result.status == mod._INFO
        assert result.skipped is True
        assert result.required is False
        assert result.data["dispatch_root"] is None
        assert spawned == []


# ---------------------------------------------------------------------------
# C4 sentinel — "Question the sink cannot answer:" per retained probe
# ---------------------------------------------------------------------------

# The subject set is the doctor's own liveness-probe registry (probes that spawn
# or dial the engine), so a new liveness probe inherits the sentinel obligation.
def _unregistered_liveness_probes(
    source: str, helpers: frozenset, registered: set
) -> set:
    """`_run_probe_*` functions whose body names a liveness spawn helper but are not registered."""
    import ast

    found = set()
    for node in ast.parse(source).body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("_run_probe_")):
            continue
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | {
            n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
        }
        if names & helpers and node.name not in registered:
            found.add(node.name)
    return found


_PROBE_MOD = _load_probe_module()
_IMPLEMENTED_IDS = dict(_PROBE_MOD.LIVENESS_PROBES) if _PROBE_MOD else {}

_SENTINEL_HEADING = "Question the sink cannot answer:"


class TestQuestionTheSinkCannotAnswerSentinel:
    """Every retained probe in _IMPLEMENTED_IDS states, in its own docstring, the
    question it asks that the op-census sink cannot answer -- making disposition
    (RETAINED, and why) machine-checkable rather than a claim nobody has to prove."""

    def test_implemented_ids_are_a_subset_of_actual_probe_functions(self) -> None:
        """_IMPLEMENTED_IDS's function names must all exist as real `_run_probe_*`
        functions on the loaded module.

        Exhaustiveness is `test_every_probe_reaching_a_spawn_helper_is_registered`'s job.
        """
        mod = _require_module()

        actual_probe_fns = {
            name for name in dir(mod) if name.startswith("_run_probe_")
        }
        missing = set(_IMPLEMENTED_IDS.values()) - actual_probe_fns
        assert not missing, (
            f"_IMPLEMENTED_IDS names function(s) no longer present on the module: "
            f"{sorted(missing)!r} — renamed or deleted without updating the dict"
        )

    def test_every_probe_reaching_a_spawn_helper_is_registered(self) -> None:
        mod = _require_module()
        source = _BIN_PROBE.read_text(encoding="utf-8")
        unregistered = _unregistered_liveness_probes(
            source, mod._LIVENESS_SPAWN_HELPERS, set(mod.LIVENESS_PROBES.values())
        )
        assert not unregistered, (
            f"probe(s) {sorted(unregistered)!r} spawn or dial the engine but are not "
            "registered via @_liveness_probe, so they carry no sentinel obligation"
        )

    def test_planted_spawning_probe_without_registration_is_caught(self) -> None:
        mod = _require_module()
        planted = (
            "def _run_probe_planted(root):\n"
            "    return _cold_ping(root)\n"
            "def _run_probe_quiet(root):\n"
            "    return 1\n"
        )
        assert _unregistered_liveness_probes(
            planted, mod._LIVENESS_SPAWN_HELPERS, set()
        ) == {"_run_probe_planted"}

    @pytest.mark.parametrize("probe_id,fn_name", sorted(_IMPLEMENTED_IDS.items()))
    def test_retained_probe_carries_sentinel_heading(
        self, probe_id: str, fn_name: str
    ) -> None:
        mod = _require_module()

        fn = getattr(mod, fn_name)
        doc = fn.__doc__ or ""

        assert probe_id in doc, (
            f"{fn_name}'s docstring must reference its own probe id {probe_id!r}"
        )
        assert _SENTINEL_HEADING in doc, (
            f"{fn_name} ({probe_id}) is RETAINED but its docstring is missing the "
            f"literal heading {_SENTINEL_HEADING!r} — every retained probe must "
            "state, in its own body, the question it asks that the dispatch sink "
            "cannot answer (pln-2026-08-27-the-undeclared-harness-and-the-"
            "redundant-probes § C4)."
        )

        # The prose following the heading must be non-trivial, not a bare label.
        #
        # Known ceiling: this is a length floor only (> 40 chars),
        # not semantic enforcement. It blocks a bare label following the
        # heading, but does not check the prose is actually phrased as a
        # question, names a concrete reason the sink cannot answer it, or
        # differs from the probe's own one-line summary — a future edit could
        # satisfy this assertion with restated-behavior filler padded past the
        # floor. Reviewed 2026-08-28 (coordinator:code-reviewer,
        # coordinatorcode-reviewer.a293fb187d8013989): all three current
        # probes' prose is genuine, but that was confirmed by reading, not by
        # this test.
        after = doc.split(_SENTINEL_HEADING, 1)[1]
        assert len(after.strip()) > 40, (
            f"{fn_name} ({probe_id}): the sentinel heading must be followed by an "
            "actual question-and-why statement, not left empty"
        )


# ---------------------------------------------------------------------------
# Every invoke remediation names the tree it must be run from
# ---------------------------------------------------------------------------


def test_invoke_probe_remediations_name_the_dispatch_root() -> None:
    """No arm of either invoke probe may hand out a rootless `invoke ping`.

    `_resolve_dispatch_root` exists because the same command returns opposite
    answers from two trees: from the published mirror it is a 65 ms ok=true,
    from a source clone it is the DR-331 no-cold-fallback refusal. A
    remediation that omits the root therefore reproduces the ruling on the
    operator's own box and reads as a broken entrypoint — sending them to
    `ops/ping.py`, which is never the cause. Two arms already interpolated
    `dispatch_root` and two did not; nothing held the other two.

    Source-level, not behavioural: it holds arms added LATER, which a fixture
    per current arm would not.
    """
    mod = _require_module()

    source = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    targets = {"_run_probe_invoke_smoke", "_run_probe_invoke_latency"}
    rootless: list[tuple[str, int]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name not in targets:
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            for kw in call.keywords or []:
                if kw.arg != "remediation":
                    continue
                # Concatenated literals and f-strings alike: collect the
                # literal fragments, and separately whether `dispatch_root`
                # is interpolated anywhere in the same expression.
                literal = "".join(
                    n.value for n in ast.walk(kw.value)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)
                )
                if "coordinator_core.invoke" not in literal:
                    continue
                names = {
                    n.id for n in ast.walk(kw.value) if isinstance(n, ast.Name)
                }
                if "dispatch_root" not in names:
                    rootless.append((node.name, kw.value.lineno))

    assert not rootless, (
        "invoke remediation names `coordinator_core.invoke` without interpolating "
        f"`dispatch_root`: {rootless}. From a source clone that command returns the "
        "DR-331 refusal, not a verdict — name the tree the probe itself dispatched "
        "from (see _resolve_dispatch_root)."
    )


# ---------------------------------------------------------------------------
# agent-klabauter.root.resolve engine rung tests
# ---------------------------------------------------------------------------


def _stub_registry(monkeypatch: pytest.MonkeyPatch, values: dict) -> None:
    import coordinator_core.machine_resolver as machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: values.get(key))


def _clear_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)


class TestRootResolveEngineRung:
    """Rung 2 reads repos.agent_klabauter, never the unstamped authoring checkout.

    Pins both sides: a stamped published engine passes; an unstamped one and
    a lone repos.agent_klabauter registration do not.
    """

    def test_published_engine_passes_without_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()
        _clear_engine_env(monkeypatch)
        engine = tmp_path / "klabauter"
        (engine / "coordinator_core").mkdir(parents=True)
        (engine / "coordinator_core" / "_engine_stamp").write_text("sha:abc\n", encoding="utf-8")
        _stub_registry(
            monkeypatch,
            {"repos.agent_klabauter": str(engine), "repos.agent_klabauter": str(_REPO_ROOT)},
        )

        result, root = mod._run_probe_agent_klabauter_root()

        assert result.status == mod._PASS, result.detail
        assert root == engine
        assert "repos.agent_klabauter" in result.detail

    def test_agent_klabauter_key_is_not_consulted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only repos.agent_klabauter registered: rung 2 yields nothing from it."""
        mod = _require_module()
        _clear_engine_env(monkeypatch)
        decoy = tmp_path / "authoring"
        decoy.mkdir()
        _stub_registry(monkeypatch, {"repos.agent_klabauter": str(decoy)})
        monkeypatch.setattr(mod, "__file__", str(tmp_path / "bare" / "bin" / "x.py"))

        root, source = mod._resolve_agent_klabauter_root()

        assert root is None
        assert "repos.agent_klabauter" in source

    def test_unstamped_published_engine_is_still_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()
        _clear_engine_env(monkeypatch)
        engine = tmp_path / "klabauter"
        (engine / "coordinator_core").mkdir(parents=True)
        _stub_registry(monkeypatch, {"repos.agent_klabauter": str(engine)})

        result, root = mod._run_probe_agent_klabauter_root()

        assert result.status == mod._BROKEN
        assert root is None
        assert "no engine stamp" in result.detail

    def test_retired_env_pin_is_still_reported_by_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()
        monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
        monkeypatch.setenv("AGENT_KLABAUTER_ROOT", str(tmp_path))
        _stub_registry(monkeypatch, {})

        root, source = mod._resolve_agent_klabauter_root()

        assert root == tmp_path
        assert "AGENT_KLABAUTER_ROOT" in source and "RETIRED" in source


# ---------------------------------------------------------------------------
# settings-home rename and legacy-home note
# ---------------------------------------------------------------------------


class TestResolveSettingsHome:
    def _env(self, monkeypatch: pytest.MonkeyPatch, home: Path, override: Optional[Path]) -> None:
        monkeypatch.setenv("CLAUDE_HOME", str(home))
        if override is None:
            monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        else:
            monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(override))

    def test_new_directory_is_the_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = _require_module()
        self._env(monkeypatch, tmp_path, None)
        assert mod._resolve_settings_home() == tmp_path / ".agent-coordinator-settings"

    def test_legacy_directory_serves_while_only_it_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()
        (tmp_path / ".coordinator-claude-settings").mkdir()
        self._env(monkeypatch, tmp_path, None)
        assert mod._resolve_settings_home() == tmp_path / ".coordinator-claude-settings"
        (tmp_path / ".agent-coordinator-settings").mkdir()
        assert mod._resolve_settings_home() == tmp_path / ".agent-coordinator-settings"

    def test_stale_override_equal_to_legacy_maps_to_new_when_it_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _require_module()
        legacy = tmp_path / ".coordinator-claude-settings"
        new = tmp_path / ".agent-coordinator-settings"
        self._env(monkeypatch, tmp_path, legacy)
        assert mod._resolve_settings_home() == legacy
        new.mkdir()
        assert mod._resolve_settings_home() == new

    def test_unrelated_override_is_kept(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = _require_module()
        (tmp_path / ".agent-coordinator-settings").mkdir()
        other = tmp_path / "elsewhere"
        self._env(monkeypatch, tmp_path, other)
        assert mod._resolve_settings_home() == other


class TestUnmovedSettingsHomeNote:
    def test_clean_box_yields_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.install.settings_home_report as shr

        mod = _require_module()
        monkeypatch.setattr(shr, "legacy_home_report", lambda **k: None)
        assert mod._unmoved_settings_home_note(tmp_path) == (None, "")

    def test_unmoved_box_reports_data_and_one_sentence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import coordinator_core.install.settings_home_report as shr

        mod = _require_module()
        report = shr.LegacyHomeReport(
            state="unmoved",
            legacy=tmp_path / "old",
            new=tmp_path / "new",
            check_command="check-cmd",
            apply_command="apply-cmd",
        )
        monkeypatch.setattr(shr, "legacy_home_report", lambda **k: report)

        data, text = mod._unmoved_settings_home_note(tmp_path)

        assert data["state"] == "unmoved" and data["apply_command"] == "apply-cmd"
        assert "\n" not in text and "not moved" in text and "check-cmd" in text

    def test_unreadable_report_is_swallowed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.install.settings_home_report as shr

        mod = _require_module()

        def boom(**k):
            raise OSError("unreadable")

        monkeypatch.setattr(shr, "legacy_home_report", boom)
        assert mod._unmoved_settings_home_note(tmp_path) == (None, "")


class TestSkippedProbeDetail:
    def test_one_line_and_hides_the_raw_exception(self) -> None:
        mod = _require_module()
        text = mod._skipped_probe_detail(ImportError("secret-module-xyz"), "the widget check")
        assert "\n" not in text
        assert "secret-module-xyz" not in text

    def test_plain_words_when_the_helper_is_unimportable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mod = _require_module()
        import coordinator_core

        monkeypatch.setitem(sys.modules, "coordinator_core.engine_failure", None)
        monkeypatch.delattr(coordinator_core, "engine_failure", raising=False)
        text = mod._skipped_probe_detail(ImportError("x"), "the widget check", "Custom effect.")
        assert "did not run the widget check" in text and text.endswith("Custom effect.")
