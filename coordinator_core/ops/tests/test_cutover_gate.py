"""
coordinator_core.ops.tests.test_cutover_gate — C6's standing regression
coverage for the gate's red case: a derived consumer absent from
confirmed_consumers must REFUSE, and the allow path (a fully-covered record)
must PASS. This is deliberately a STANDING pytest assertion — unlike C6's
OTHER deliverable (the live DR-084 refusal, recorded as a one-shot artifact
in the closed-reason-terminal.md cutover record's own derivation_history,
never as a pytest assertion here — Review: the Director of Engineering-cutover-review F9, see
docs/plans/2026-07-25-cutover-state-machine.md § C6).

Does NOT re-cover the handler's other agreement legs (narrowing,
foreign-repo fail-closed, signal-2 re-verification dispatch) — those are
C4b's test_cutover_gate_handler.py, which this file does not duplicate or
collide with; nor derive()'s own derivation-mode correctness (C4a's
test_cutover_gate_derivation.py).

Assertion style follows house convention (test_block_reviewer_bash_outside_
allowlist.py:143-149): assert on the verdict AND on load-bearing substrings
of the refusal reason, not the verdict alone.

Spec backlink: coordinator-content-repo:pln-cutover-state-machine-a-phase--96db57 § C6 (Review:
The Director of Engineering-cutover-review F9).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.cutover_gate import _cutover_gate


def _write_record(
    tmp_path: Path,
    *,
    confirmed_consumers: list | None = None,
) -> Path:
    fm: dict = {
        "surface": "test surface — red case regression",
        "phase": "dual-write",
        "confirmed_consumers": confirmed_consumers or [],
        "gate_source": {
            "kind": "value-vocabulary",
            "pattern": "TARGET_TOKEN",
            "paths": ["sub"],
            "repos": [{"repo": "coordinator-content-repo", "foreign": False}],
        },
    }
    fm_text = yaml.safe_dump(fm, default_flow_style=False, sort_keys=False)
    record_path = tmp_path / "record.md"
    record_path.write_text(f"---\n{fm_text}---\n\n# Test record\n", encoding="utf-8")
    return record_path


def _write_consumer_writer(tmp_path: Path, filename: str) -> None:
    sub = tmp_path / "sub"
    sub.mkdir(exist_ok=True)
    (sub / filename).write_text('TOKEN = "TARGET_TOKEN"\n', encoding="utf-8")


def _gate(params: dict, repo_root) -> dict:
    return asyncio.run(_cutover_gate(params, repo_root=repo_root))


def test_derived_consumer_absent_from_confirmed_refuses(tmp_path: Path) -> None:
    _write_consumer_writer(tmp_path, "unconfirmed_writer.py")
    record_path = _write_record(tmp_path, confirmed_consumers=[])

    result = _gate({"record": str(record_path)}, tmp_path / ".git")

    assert result["exit_code"] == 2
    assert "VERDICT=REFUSE" in result["verdict_line"]
    refusal_notes = [n for n in result["notes"] if "no matching" in n.lower()]
    assert refusal_notes, result["notes"]
    assert "coordinator-content-repo:sub/unconfirmed_writer.py" in refusal_notes[0]
    assert "confirmed_consumers entry" in refusal_notes[0]


def test_derived_consumer_absent_from_confirmed_refuses_even_with_other_confirmed(
    tmp_path: Path,
) -> None:
    _write_consumer_writer(tmp_path, "confirmed_writer.py")
    _write_consumer_writer(tmp_path, "unconfirmed_writer.py")
    record_path = _write_record(
        tmp_path,
        confirmed_consumers=[
            {
                "id": "coordinator-content-repo:sub/confirmed_writer.py",
                "verified_by": {"kind": "probe-op-key", "ref": "ping"},
                "verified_at": "2026-07-25",
            }
        ],
    )

    result = _gate({"record": str(record_path)}, tmp_path / ".git")

    assert result["exit_code"] == 2
    assert "VERDICT=REFUSE" in result["verdict_line"]
    refusal_notes = [n for n in result["notes"] if "no matching" in n.lower()]
    assert refusal_notes, result["notes"]
    assert "coordinator-content-repo:sub/unconfirmed_writer.py" in refusal_notes[0]


def test_fully_covered_record_passes(tmp_path: Path) -> None:
    _write_consumer_writer(tmp_path, "writer.py")
    record_path = _write_record(
        tmp_path,
        confirmed_consumers=[
            {
                "id": "coordinator-content-repo:sub/writer.py",
                "verified_by": {"kind": "probe-op-key", "ref": "ping"},
                "verified_at": "2026-07-25",
            }
        ],
    )

    result = _gate({"record": str(record_path)}, tmp_path / ".git")

    assert result["exit_code"] == 0
    assert "VERDICT=PASS" in result["verdict_line"]
    assert result["derivation_history_entry"]["derived_count"] == 1


def test_sibling_commitment_ref_resolves_flat_sharded_and_moved(tmp_path: Path) -> None:
    from coordinator_core.frontmatter import schema_validate
    from coordinator_core.ops import cutover_gate

    ledger = tmp_path / "state" / "cross-repo-commitments"
    name = "2026-07-01-x.yaml"
    prefix = "state/cross-repo-commitments/"

    def put(rel: str) -> Path:
        target = ledger / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("status: fulfilled\n", encoding="utf-8")
        return target

    def ok(ref: str) -> bool:
        return cutover_gate._reverify_sibling_commitment_ref(ref, tmp_path)[0]

    flat = put(name)
    assert ok(name) and ok(prefix + name)
    flat.unlink()

    sharded = put(f"2026-07/{name}")
    assert ok(name) and ok(prefix + name) and ok(f"{prefix}2026-07/{name}")
    sharded.unlink()

    put(f"2026-08/{name}")
    (ledger / "REDIRECTS.md").write_text(f"| {prefix}{name} | {prefix}2026-08/{name} |\n", encoding="utf-8")
    assert ok(name) and ok(prefix + name)

    for regex in (cutover_gate._SIBLING_COMMITMENT_REF_RE, schema_validate._CUTOVER_SIBLING_COMMITMENT_REF_RE):
        assert regex.match(f"{prefix}2026-07/{name}")
        assert not regex.match(f"2026-07/{name}")
        assert not regex.match(f"{prefix}elsewhere/{name}")


def test_commitment_schema_routes_flat_and_month_paths_only() -> None:
    from coordinator_core.frontmatter import schema_validate

    schemas = schema_validate.load_schemas(Path(schema_validate.__file__).parent / "schemas")

    def schema_of(rel: str) -> str | None:
        hit = schema_validate.match_schema_for_path(f"state/cross-repo-commitments/{rel}", schemas)
        return hit and hit["schemaName"]

    assert schema_of("2026-07-01-x.yaml") == "cross-repo-commitment"
    assert schema_of("2026-07/2026-07-01-x.yaml") == "cross-repo-commitment"
    assert schema_of("elsewhere/2026-07-01-x.yaml") is None


def _pin_root(root: Path, pin: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{pin}"\n---\n', encoding="utf-8")
    return root


def test_foreign_root_with_an_unresolved_pin_refuses_every_ref_without_spawning(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import cutover_gate

    monkeypatch.setattr(cutover_gate.subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
    root = _pin_root(tmp_path / "foreign", "/no/such/python-xyz")
    out = cutover_gate._run_pytest_batch(root, ["tests/test_a.py::test_x", "tests/test_b.py::test_y"])
    assert set(out) == {"tests/test_a.py::test_x", "tests/test_b.py::test_y"}
    assert all(ok is False and "interpreter-pin-defect" in detail for ok, detail in out.values())


def test_foreign_root_runs_its_distinct_pin_and_an_engine_root_keeps_the_engine_interpreter(tmp_path: Path, monkeypatch) -> None:
    import subprocess as sp

    from coordinator_core.ops import cutover_gate
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_imports_pytest", lambda command: True)
    pin = tmp_path / "bin" / "python3.13"
    pin.parent.mkdir()
    pin.write_text("")
    pin.chmod(0o755)
    seen: list = []

    def fake_run(argv, **kwargs):
        seen.append(argv[0])
        return sp.CompletedProcess(argv, 0, stdout="PASSED tests/test_a.py::test_x\n", stderr="")

    monkeypatch.setattr(cutover_gate.subprocess, "run", fake_run)
    foreign = _pin_root(tmp_path / "foreign", str(pin))
    assert cutover_gate._run_pytest_batch(foreign, ["tests/test_a.py::test_x"])["tests/test_a.py::test_x"][0] is True
    engine = tmp_path / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    cutover_gate._run_pytest_batch(engine, ["tests/test_a.py::test_x"])
    assert seen == [str(pin), cutover_gate.sys.executable]
