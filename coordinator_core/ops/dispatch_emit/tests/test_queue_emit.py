"""
coordinator_core.ops.dispatch_emit.tests.test_queue_emit

Purpose: pins C8's entrypoint -- ``queue_emit.py`` plus `dispatch.emit`'s
queue route (``op.py``) and the CLI flags (``cli.py``) -- against every named
assertion in docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md's C8 row.
One file, per overengineering-reviewer #9.

Spec backlink: docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md § Design
§ Entrypoint, Tasks § C8.
"""
from __future__ import annotations

import inspect
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.op import (
    QueuePlanConflictError,
    _dispatch_emit,
    emission_receipt_path,
)
from coordinator_core.ops.dispatch_emit.queue_emit import (
    QueueEmission,
    QueuePathEscapeError,
    emit_queue_script,
)
from coordinator_core.ops.dispatch_emit.queue_select import select_rows

from .conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit import grind_admission
from coordinator_core.win_portability import no_console_passthrough_kwargs

_FIXTURE_PROFILE_DIR = Path(__file__).parent / "fixtures" / "queue-profiles"
_STANDARD_CEILING = 40  # the fixture profile's standard appetite max_agent_calls
_FIXTURE_BATCH_SIZE = 4  # the fixture profile's batch_size default


def _admitted_at(n_rows: int, max_agent_calls: int) -> int:
    """Rows grind_admission's live estimate admits for ``n_rows`` under ``max_agent_calls``."""
    ids = [f"row{i}" for i in range(n_rows)]
    return len(grind_admission.admit(
        ids, max_agent_calls=max_agent_calls, budget_tokens=None, batch_size=_FIXTURE_BATCH_SIZE
    ).admitted)


def _covering_ceiling(n_rows: int) -> int:
    """Smallest max_agent_calls whose live estimate admits every one of ``n_rows``."""
    ceiling = grind_admission.run_agent_calls(n_rows, _FIXTURE_BATCH_SIZE)
    assert _admitted_at(n_rows, ceiling) == n_rows
    return ceiling


def _write_row(path: Path, **fields) -> None:
    lines = []
    for key, value in fields.items():
        if isinstance(value, list):
            rendered = "[" + ", ".join(json.dumps(v) for v in value) + "]"
            lines.append(f"{key}: {rendered}")
        elif isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, (int, float)):
            lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {json.dumps(value)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _base_row(**overrides) -> dict:
    row = dict(
        created="2026-09-21",
        title="a bug row",
        body="a body",
        status="open",
        surface="coordinator_core/x",
        severity="P2",
    )
    row.update(overrides)
    return row


def _write_ledger_line(ledger_path: Path, **fields) -> None:
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(fields, sort_keys=True) + "\n")


def _setup_repo(tmp_path: Path, *, n_rows: int = 3) -> tuple[Path, Path, Path]:
    """A tmp repo with a queue dir of ``n_rows`` fixture rows plus the run
    dir queue-grind emits into. Returns (repo_root, queue_dir, run_dir)."""
    repo_root = tmp_path
    (repo_root / ".git").mkdir()
    queue_dir = repo_root / "state" / "bug-backlog"
    queue_dir.mkdir(parents=True)
    for i in range(n_rows):
        _write_row(queue_dir / f"row{i}.yaml", **_base_row(severity="P0"))
    run_dir = repo_root / "state" / "queue-grind" / "fixture" / "run-1"
    run_dir.mkdir(parents=True)
    return repo_root, queue_dir, run_dir


def _profile_dir_with_max_agent_calls(profile_dir: Path, max_agent_calls: int) -> Path:
    """A copy of the fixture profile whose first (standard) appetite sets ``max_agent_calls``."""
    profile_dir.mkdir(parents=True)
    source = (_FIXTURE_PROFILE_DIR / "fixture.yaml").read_text(encoding="utf-8")
    assert "max_agent_calls: 40" in source
    (profile_dir / "fixture.yaml").write_text(
        source.replace("max_agent_calls: 40", f"max_agent_calls: {max_agent_calls}", 1),
        encoding="utf-8",
    )
    return profile_dir


def _batches_const(script: str) -> list:
    line = next(ln for ln in script.splitlines() if ln.startswith("const BATCHES = "))
    return json.loads(line[len("const BATCHES = "):-1])


def _script_string_const(script: str, name: str) -> str:
    line = next(ln for ln in script.splitlines() if ln.startswith(f"const {name} = "))
    return line[len(f"const {name} = "):-1].strip("'\"")


def _batched_row_ids(script: str) -> list:
    return [row if isinstance(row, str) else row["row_id"] for b in _batches_const(script) for row in b["rows"]]


def _emit(tmp_path: Path, *, n_rows: int = 3, **overrides) -> QueueEmission:
    repo_root, queue_dir, run_dir = _setup_repo(tmp_path, n_rows=n_rows)
    kwargs: dict = dict(
        profile="fixture",
        appetite="standard",
        overrides=None,
        queue=[queue_dir],
        profile_dir=_FIXTURE_PROFILE_DIR,
        repo_root=repo_root,
        run_dir=run_dir,
        session_id="sess1",
        agent_type_host=None,
        **REVIEW_KW,
    )
    kwargs.update(overrides)
    return emit_queue_script(kwargs.pop("profile"), kwargs.pop("appetite"), kwargs.pop("overrides"), **kwargs)


# ---------------------------------------------------------------------------
# End-to-end over a tmp repo + receipt extras
# ---------------------------------------------------------------------------


def test_emit_queue_script_end_to_end(tmp_path: Path) -> None:
    emission = _emit(tmp_path)
    assert isinstance(emission, QueueEmission)
    assert emission.script
    extras = emission.receipt_extras
    assert extras["profile"] == "fixture"
    assert extras["appetite"] == "standard"
    assert "profile_digest" in extras and len(extras["profile_digest"]) == 64
    assert "manifest_digest" in extras and len(extras["manifest_digest"]) == 64
    assert extras["source"] is None
    assert isinstance(extras["resolved_knobs"], dict)
    assert extras["reemit"][0] == "emit-dispatch-workflow.py"
    assert extras["reemit"][1:3] == ["--profile", "fixture"]
    assert "plan" not in extras


def test_receipt_claimed_block_names_rows_a_live_peer_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import claims, liveness

    repo_root, _queue, _run = _setup_repo(tmp_path)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sid-peer")
    assert claims.claim_artifact(
        "row", "state/bug-backlog/row0.yaml", baton_repo_root=str(repo_root), cwd=str(repo_root)
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sid-me")
    emission = emit_queue_script(
        "fixture",
        "standard",
        None,
        queue=[repo_root / "state" / "bug-backlog"],
        profile_dir=_FIXTURE_PROFILE_DIR,
        repo_root=repo_root,
        run_dir=repo_root / "state" / "queue-grind" / "fixture" / "run-1",
        session_id="sess1",
        **REVIEW_KW,
    )
    assert emission.receipt_extras["claimed"] == {
        "count": 1,
        "rows": [{"row_id": "row0", "holder_session": "sid-peer"}],
    }
    assert "row0" not in _batched_row_ids(emission.script)


def test_receipt_claimed_block_is_empty_without_claims(tmp_path: Path) -> None:
    emission = _emit(tmp_path)
    assert emission.receipt_extras["claimed"] == {"count": 0, "rows": []}


def test_21_row_emit_at_standard_ceiling_admits_16_and_names_5(tmp_path: Path) -> None:
    emission = _emit(tmp_path, n_rows=21)
    not_admitted = emission.receipt_extras["not_admitted"]
    run_order = sorted(f"row{i}" for i in range(21))
    admitted = _admitted_at(21, _STANDARD_CEILING)
    assert 0 < admitted < 21
    assert not_admitted["count"] == 21 - admitted
    assert not_admitted["row_ids"] == run_order[admitted:]
    assert not_admitted["arithmetic"]["admitted_count"] == admitted
    assert emission.receipt_extras["admitted_count"] == admitted
    assert _batched_row_ids(emission.script) == run_order[:admitted]


def test_21_row_emit_under_a_ceiling_that_covers_all_admits_all(tmp_path: Path) -> None:
    profile_dir = _profile_dir_with_max_agent_calls(tmp_path / "profiles", _covering_ceiling(21))
    emission = _emit(tmp_path, n_rows=21, profile_dir=profile_dir)
    assert emission.receipt_extras["not_admitted"]["count"] == 0
    assert emission.receipt_extras["admitted_count"] == 21
    assert len(_batched_row_ids(emission.script)) == 21


def test_receipt_manifest_digest_matches_the_scripts_frozen_digest(tmp_path: Path) -> None:
    emission = _emit(tmp_path, n_rows=21)
    assert emission.receipt_extras["manifest_digest"] == _script_string_const(emission.script, "MANIFEST_DIGEST")


def test_receipt_extras_reemit_argv_round_trips_through_cli(tmp_path: Path) -> None:
    repo_root, queue_dir, run_dir = _setup_repo(tmp_path)
    emission = emit_queue_script(
        "fixture",
        "standard",
        {"limit": 2},
        queue=[queue_dir],
        profile_dir=_FIXTURE_PROFILE_DIR,
        repo_root=repo_root,
        run_dir=run_dir,
        session_id="sess1",
        **REVIEW_KW,
    )
    reemit = emission.receipt_extras["reemit"]
    assert "--limit" in reemit
    assert reemit[reemit.index("--limit") + 1] == "2"


# ---------------------------------------------------------------------------
# Containment refusals
# ---------------------------------------------------------------------------


def test_queue_dir_outside_repo_root_refused(tmp_path: Path) -> None:
    repo_root, queue_dir, run_dir = _setup_repo(tmp_path)
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    with pytest.raises(QueuePathEscapeError):
        emit_queue_script(
            "fixture",
            "standard",
            None,
            queue=[outside],
            profile_dir=_FIXTURE_PROFILE_DIR,
            repo_root=repo_root,
            run_dir=run_dir,
        )


def test_run_dir_outside_repo_root_refused(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    outside_run_dir = tmp_path.parent / f"outside-run-{tmp_path.name}"
    with pytest.raises(QueuePathEscapeError):
        emit_queue_script(
            "fixture",
            "standard",
            None,
            queue=[queue_dir],
            profile_dir=_FIXTURE_PROFILE_DIR,
            repo_root=repo_root,
            run_dir=outside_run_dir,
        )


# ---------------------------------------------------------------------------
# Cross-repo contract pin (eng-director F1)
# ---------------------------------------------------------------------------


def _expected_signature() -> inspect.Signature:
    def emit_queue_script(
        profile: str,
        appetite: str = "standard",
        overrides: Optional[Mapping[str, Any]] = None,
        *,
        queue: Sequence[Path],
        profile_dir: Path,
        repo_root: Path,
        run_dir: Path,
        session_id: Optional[str] = None,
        agent_type_host: Optional[str] = None,
        preamble: Optional[str] = None,
        commit_trailers: Sequence[str] = (),
        review_roster_fragment: Optional[dict] = None,
        review_stage_schemas: Optional[dict] = None,
        stage_models: Optional[Mapping[str, str]] = None,
        tagged_row_ids: Optional[frozenset[str]] = None,
        targeted_runner: bool = False,
    ) -> QueueEmission: ...

    return inspect.signature(emit_queue_script)


def test_entrypoint_signature_pinned_to_the_design_doc() -> None:
    assert inspect.signature(emit_queue_script) == _expected_signature()


def test_queue_emission_fields_pinned_to_the_design_doc() -> None:
    assert QueueEmission._fields == ("script", "receipt_extras")


# ---------------------------------------------------------------------------
# Perf: a synthetic 900-row queue, half seeded in the ledger, under 500ms,
# zero spawns (overengineering-reviewer #8; eng-director F7 -- seeded, not
# cold-path-only)
# ---------------------------------------------------------------------------


def _run_900_row_perf(tmp_path, monkeypatch, profile_dir) -> QueueEmission:
    repo_root = tmp_path
    (repo_root / ".git").mkdir()
    queue_dir = repo_root / "state" / "bug-backlog"
    queue_dir.mkdir(parents=True)
    run_dir = repo_root / "state" / "queue-grind" / "fixture" / "run-1"
    run_dir.mkdir(parents=True)

    n = 900
    severities = ["P0", "P1", "P2", "P3"]
    row_digests = {}
    for i in range(n):
        row_path = queue_dir / f"row{i}.yaml"
        _write_row(row_path, **_base_row(severity=severities[i % 4]))
        row_digests[f"row{i}"] = __import__("hashlib").sha256(row_path.read_bytes()).hexdigest()

    ledger_dir = repo_root / "state" / "queue-grind" / "fixture"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ledger_dir / "seed.jsonl"
    for i in range(0, n, 2):  # half the rows
        row_id = f"row{i}"
        _write_ledger_line(
            ledger_path,
            row_id=row_id,
            digest=row_digests[row_id],
            stage="triage",
            verdict="confirmed-bug",
        )

    calls = []
    original_init = subprocess.Popen.__init__

    def _counting_init(self, *args, **kwargs):
        calls.append((args, kwargs))
        return original_init(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", _counting_init)

    start = time.process_time()
    emission = emit_queue_script(
        "fixture",
        "standard",
        None,
        queue=[queue_dir],
        profile_dir=profile_dir,
        repo_root=repo_root,
        run_dir=run_dir,
        session_id="sess1",
        **REVIEW_KW,
    )
    elapsed_ms = (time.process_time() - start) * 1000.0

    assert calls == []
    assert elapsed_ms < 500.0
    assert emission.script
    return emission


def test_synthetic_900_row_queue_seeded_ledger_perf_zero_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emission = _run_900_row_perf(tmp_path, monkeypatch, _FIXTURE_PROFILE_DIR)
    assert emission.receipt_extras["not_admitted"]["count"] == 900 - _admitted_at(900, _STANDARD_CEILING)


def test_synthetic_900_row_queue_fully_admitted_composes_all_rows_zero_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emission = _run_900_row_perf(
        tmp_path, monkeypatch, _profile_dir_with_max_agent_calls(tmp_path / "profiles", _covering_ceiling(900))
    )
    assert emission.receipt_extras["not_admitted"]["count"] == 0
    assert len(_batches_const(emission.script)) >= 900 // 12


# ---------------------------------------------------------------------------
# op.py: LF-only write, plan: null, refusals, CLI round-trip
# ---------------------------------------------------------------------------


def _dispatch_queue_emit(tmp_path, **extra):
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    output_path = tmp_path / "queue-grind" / "emitted.mjs"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    params = {
        "queue": [str(queue_dir)],
        "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR),
        "output_path": str(output_path),
    }
    params.update(extra)
    result = _dispatch_emit(params, repo_root=repo_root)
    return result, output_path, repo_root, queue_dir


def test_op_writes_script_and_receipt_lf_only_with_plan_null(tmp_path: Path) -> None:
    result, output_path, _repo_root, _queue_dir = _dispatch_queue_emit(tmp_path)

    raw_script = output_path.read_bytes()
    assert b"\r\n" not in raw_script

    receipt_path = emission_receipt_path(output_path.resolve())
    raw_receipt = receipt_path.read_text(encoding="utf-8")
    assert "\r\n" not in raw_receipt
    receipt = json.loads(raw_receipt)
    assert receipt["plan"] is None
    assert receipt["profile"] == "fixture"
    assert receipt["queue"] == [str(_queue_dir)]
    assert result["ok"] is True


def test_op_refuses_queue_and_plan_together(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    params = {
        "queue": [str(queue_dir)],
        "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR),
        "plan_path": "some/plan.md",
        "output_path": str(output_path),
    }
    with pytest.raises(QueuePlanConflictError):
        _dispatch_emit(params, repo_root=repo_root)


def test_op_refuses_foreign_overwrite(tmp_path: Path) -> None:
    # Both calls pin an EXPLICIT, distinct session_id rather than relying on
    # ambient ``resolve_session_id()`` fallback being empty. In any shell
    # where CLAUDE_CODE_SESSION_ID/CLAUDE_SESSION_ID/COORDINATOR_SESSION_ID
    # is set (e.g. this repo's own tests run from inside a Claude Code
    # session), that ambient id resolves identically for both calls in the
    # same process, so an un-pinned second call reads its own receipt back
    # and legitimately treats it as "re-emitting your own output" --
    # `_refuse_foreign_emission`'s documented, correct behavior, not a bug.
    # Pinning two distinct ids simulates an actual foreign session
    # regardless of the ambient environment.
    result, output_path, repo_root, queue_dir = _dispatch_queue_emit(
        tmp_path, session_id="session-a"
    )

    output_path.write_bytes(b"// a different session's emission\n")

    params = {
        "queue": [str(queue_dir)],
        "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR),
        "output_path": str(output_path),
        "session_id": "session-b",
    }
    from coordinator_core.ops.dispatch_emit.op import ForeignEmissionError

    with pytest.raises(ForeignEmissionError):
        _dispatch_emit(params, repo_root=repo_root)


def test_op_refuses_queue_route_with_no_repo_root_or_target_root(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    params = {
        "queue": [str(queue_dir)],
        "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR),
        "output_path": str(output_path),
    }
    with pytest.raises(op_module.QueueRootMissingError):
        _dispatch_emit(params, repo_root=None)


def test_op_resolves_relative_queue_dir_against_target_root(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    output_path = repo_root / "queue-grind" / "emitted.mjs"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    relative_queue = str(queue_dir.relative_to(repo_root))
    params = {
        "queue": [relative_queue],
        "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR),
        "output_path": str(output_path),
        "target_root": str(repo_root),
    }
    result = _dispatch_emit(params, repo_root=None)
    assert result["ok"] is True


def test_cli_round_trip_produces_same_bytes_as_the_op(tmp_path: Path) -> None:
    result, output_path, repo_root, queue_dir = _dispatch_queue_emit(tmp_path)
    op_bytes = output_path.read_bytes()

    # Same parent directory as the op's own output_path -- `run_dir` is the
    # guarded output path's PARENT, so a different parent would legitimately
    # emit a different script (the run_dir string is baked into it).
    cli_output = output_path.parent / "cli-out.workflow.mjs"
    argv = [
        "--queue", str(queue_dir),
        "--profile", "fixture",
        "--profile-dir", str(_FIXTURE_PROFILE_DIR),
        "--out", str(cli_output),
        "--repo-root", str(repo_root),
    ]
    exit_code = cli_module.main(argv)
    assert exit_code == cli_module.EXIT_OK
    assert cli_output.read_bytes() == op_bytes


def test_cli_omitted_profile_dir_defaults_to_content_root_queue_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # klabauter#51: every published command emits without --profile-dir.
    result, output_path, repo_root, queue_dir = _dispatch_queue_emit(tmp_path)
    content_root = tmp_path / "plugin-root"
    (content_root / "queue-profiles").mkdir(parents=True)
    (content_root / "queue-profiles" / "fixture.yaml").write_bytes(
        (_FIXTURE_PROFILE_DIR / "fixture.yaml").read_bytes()
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(content_root))
    monkeypatch.delenv("COORDINATOR_SOURCE_MODE", raising=False)
    cli_output = output_path.parent / "cli-default-dir.workflow.mjs"
    argv = [
        "--queue", str(queue_dir),
        "--profile", "fixture",
        "--out", str(cli_output),
        "--repo-root", str(repo_root),
    ]
    assert cli_module.main(argv) == cli_module.EXIT_OK
    receipt = json.loads(emission_receipt_path(cli_output.resolve()).read_text(encoding="utf-8"))
    reemit = receipt["reemit"]
    assert reemit[reemit.index("--profile-dir") + 1] == str(content_root / "queue-profiles")


def test_cli_omitted_profile_dir_with_no_default_profile_names_the_probed_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    content_root = tmp_path / "plugin-root"
    content_root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(content_root))
    monkeypatch.delenv("COORDINATOR_SOURCE_MODE", raising=False)
    argv = [
        "--queue", str(queue_dir),
        "--profile", "fixture",
        "--out", str(tmp_path / "out.mjs"),
        "--repo-root", str(repo_root),
    ]
    assert cli_module.main(argv) == cli_module.EXIT_USAGE
    assert str(content_root / "queue-profiles" / "fixture.yaml") in capsys.readouterr().err


def test_cli_malformed_where_json_is_exit_usage(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    argv = [
        "--queue", str(queue_dir),
        "--profile", "fixture",
        "--profile-dir", str(_FIXTURE_PROFILE_DIR),
        "--out", str(tmp_path / "out.mjs"),
        "--repo-root", str(repo_root),
        "--where", "{not valid json",
    ]
    assert cli_module.main(argv) == cli_module.EXIT_USAGE


def test_cli_where_without_queue_route_is_exit_usage(tmp_path: Path) -> None:
    repo_root, _queue_dir, _run_dir = _setup_repo(tmp_path)
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("# a plan\n", encoding="utf-8")
    argv = [
        "--plan", str(plan_path),
        "--out", str(tmp_path / "out.mjs"),
        "--repo-root", str(repo_root),
        "--where", '{"a": 1}',
    ]
    assert cli_module.main(argv) == cli_module.EXIT_USAGE


def test_stage_models_triage_haiku_lands_once_and_in_reemit_argv(tmp_path: Path) -> None:
    for name in "abc":
        (tmp_path / name).mkdir()
    plain = _emit(tmp_path / "a")
    haiku = _emit(tmp_path / "b", stage_models={"triage": "haiku"})
    sonnet = _emit(tmp_path / "c", stage_models={"triage": "sonnet"})
    pinned = plain.script.count("model: 'haiku'")
    assert pinned == 9
    assert haiku.script.count("model: 'haiku'") == pinned
    assert sonnet.script.count("model: 'haiku'") == pinned - 1
    assert re.search(r"label: 'triage'[^\n]*?model: 'haiku'", plain.script)
    assert re.search(r"label: 'triage'[^\n]*?model: 'sonnet'", sonnet.script)
    argv = haiku.receipt_extras["reemit"]
    assert argv[argv.index("--stage-model") + 1] == "triage=haiku"
    assert "--stage-model" not in plain.receipt_extras["reemit"]


def test_stage_models_absent_script_is_unchanged(tmp_path: Path) -> None:
    for name in "abc":
        (tmp_path / name).mkdir()
    a = _emit(tmp_path / "a")
    b = _emit(tmp_path / "b", stage_models=None)
    c = _emit(tmp_path / "c", stage_models={})
    assert a.script == b.script == c.script


def test_queue_emit_preserves_a_dotted_stage_model(tmp_path: Path) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    out = tmp_path / "queue-grind" / "emitted.mjs"
    out.parent.mkdir(parents=True, exist_ok=True)
    _dispatch_emit({
        "queue": [str(queue_dir)], "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR), "output_path": str(out),
        "stage_models": {"triage": "gpt-6.2-sol"},
    }, repo_root=repo_root)
    script = out.read_text(encoding="utf-8")
    assert re.search(r"label: 'triage'[^\n]*?model: 'gpt-6\.2-sol'", script)


@pytest.mark.parametrize(
    "bad", [{"nope": "haiku"}, {"triage": "ha iku"}, {"triage": "-x"}, {"triage": "gpt-6..2-sol"}]
)
def test_op_refuses_bad_stage_models_before_writing(tmp_path: Path, bad) -> None:
    repo_root, queue_dir, _run_dir = _setup_repo(tmp_path)
    out = tmp_path / "queue-grind" / "emitted.mjs"
    out.parent.mkdir(parents=True, exist_ok=True)
    params = {
        "queue": [str(queue_dir)], "profile": "fixture",
        "profile_dir": str(_FIXTURE_PROFILE_DIR), "output_path": str(out),
        "stage_models": bad,
    }
    with pytest.raises(ValueError) as exc:
        _dispatch_emit(params, repo_root=repo_root)
    offender = next(iter(bad)) if next(iter(bad)) not in {"triage"} else next(iter(bad.values()))
    assert offender in str(exc.value)
    assert not out.exists()


# ---------------------------------------------------------------------------
# End-to-end resume (apm review -- C2/C8 fold-in over a real emit/ledger/
# re-emit cycle)
# ---------------------------------------------------------------------------


def test_end_to_end_resume_over_a_seeded_ledger(tmp_path: Path) -> None:
    repo_root = tmp_path
    (repo_root / ".git").mkdir()
    queue_dir = repo_root / "state" / "bug-backlog"
    queue_dir.mkdir(parents=True)
    run_dir = repo_root / "state" / "queue-grind" / "fixture" / "run-1"
    run_dir.mkdir(parents=True)

    import hashlib

    rows = {
        "committed": _base_row(severity="P0"),
        "midbatch": _base_row(severity="P0"),
        "changed": _base_row(severity="P0"),
    }
    digests = {}
    for row_id, fields in rows.items():
        row_path = queue_dir / f"{row_id}.yaml"
        _write_row(row_path, **fields)
        digests[row_id] = hashlib.sha256(row_path.read_bytes()).hexdigest()

    ledger_dir = repo_root / "state" / "queue-grind" / "fixture"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ledger_dir / "run.jsonl"

    # `committed`: passed every stage through commit, digest matches -- a
    # partial run that fully landed.
    for stage in ("triage", "fix", "verify", "commit"):
        _write_ledger_line(
            ledger_path, row_id="committed", digest=digests["committed"], stage=stage
        )
    # `midbatch`: passed triage and fix, but the run stopped before verify/
    # commit -- digest matches, so triage/fix are skipped and the row resumes
    # from verify.
    for stage in ("triage", "fix"):
        _write_ledger_line(
            ledger_path, row_id="midbatch", digest=digests["midbatch"], stage=stage
        )
    # `changed`: the ledger's last digest does not match the row's current
    # bytes -- the row content changed since the ledger was written, so it
    # re-runs from scratch despite carrying ledger history.
    _write_ledger_line(
        ledger_path, row_id="changed", digest="0" * 64, stage="triage"
    )

    # The exact selector call `emit_queue_script` makes internally, over the
    # SAME inputs re-emit would use -- the manifest is what "the manifest
    # skips exactly the committed-and-digest-matching stages" is about.
    manifest = select_rows(
        [queue_dir],
        where=None,
        order=("severity", "asc"),
        limit=None,
        batch_key=["severity"],
        batch_sizes={"default": 4, "@unkeyed": 4},
        row_id_key="@stem",
        profile="fixture",
        repo_root=repo_root,
        absent_sentinels={"owner": ("none", "N/A")},
    )
    by_id = {e.row_id: e for e in manifest.entries}

    assert set(by_id["committed"].skip_stages) == {"triage", "fix", "verify", "commit"}
    assert set(by_id["midbatch"].skip_stages) == {"triage", "fix"}
    assert "commit" not in by_id["midbatch"].skip_stages
    assert by_id["changed"].skip_stages == ()

    # Reconcile counts against the seeded ledger: exactly one row already
    # settled (skip covers commit), one resumes mid-flight (skip nonempty,
    # short of commit), one re-runs from scratch (skip empty).
    settled = [e for e in manifest.entries if "commit" in e.skip_stages]
    resumed = [
        e for e in manifest.entries if e.skip_stages and "commit" not in e.skip_stages
    ]
    rerun = [e for e in manifest.entries if not e.skip_stages]
    assert [e.row_id for e in settled] == ["committed"]
    assert [e.row_id for e in resumed] == ["midbatch"]
    assert [e.row_id for e in rerun] == ["changed"]

    # `emit_queue_script` -- the public entrypoint -- runs cleanly over the
    # same inputs and folds in the same ledger without raising.
    emission = emit_queue_script(
        "fixture",
        "standard",
        None,
        queue=[queue_dir],
        profile_dir=_FIXTURE_PROFILE_DIR,
        repo_root=repo_root,
        run_dir=run_dir,
        session_id="sess1",
        **REVIEW_KW,
    )
    assert emission.script
    assert emission.receipt_extras["manifest_digest"] == manifest.digest


# ---------------------------------------------------------------------------
# commit_trailers threading
# ---------------------------------------------------------------------------

_TRAILER = "Host-Trailer: queue-grind-7"


def test_emit_queue_script_puts_trailers_in_commit_prompt(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with_trailer = _emit(tmp_path / "a", commit_trailers=[_TRAILER]).script
    without = _emit(tmp_path / "b").script
    assert json.dumps([_TRAILER]) in with_trailer
    assert _TRAILER not in without


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_dispatch_queue_emit_carries_repo_trailer_into_script(tmp_path: Path) -> None:
    repo_root, _queue_dir, _run_dir = _setup_repo(tmp_path)
    (repo_root / ".git").rmdir()
    git_setup.run(["git", "init", "-q", str(repo_root)], check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "-C", str(repo_root), "config", "--add", "coordinator.commitTrailer", _TRAILER],
        check=True, **no_console_passthrough_kwargs(),
    )
    output_path = tmp_path / "queue-grind" / "emitted.mjs"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _dispatch_emit(
        {
            "queue": [str(repo_root / "state" / "bug-backlog")],
            "profile": "fixture",
            "profile_dir": str(_FIXTURE_PROFILE_DIR),
            "output_path": str(output_path),
        },
        repo_root=repo_root,
    )
    assert json.dumps([_TRAILER]) in output_path.read_text()


def test_a_profile_outside_the_mechanical_close_set_carries_no_run_budget(tmp_path: Path) -> None:
    emission = _emit(tmp_path, n_rows=20)
    assert "budget" not in emission.receipt_extras and "deferred" not in emission.receipt_extras
    assert len(_batched_row_ids(emission.script)) == _admitted_at(20, _STANDARD_CEILING)
