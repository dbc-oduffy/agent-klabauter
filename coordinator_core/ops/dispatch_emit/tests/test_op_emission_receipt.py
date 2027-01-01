"""
Tests for the provenance receipt ``dispatch.emit`` writes beside every
emitted script (``coordinator_core.ops.dispatch_emit.op``).

The receipt's shape is a cross-repo contract with coordinator-content-repo's wrapper CLI
``coordinator/bin/emit-dispatch-workflow.py`` (the other producer) and a
DoE-side hook (the consumer, which verifies ``sha256`` against the script
bytes). These tests pin the keys, the digest, the best-effort failure mode,
and the fact that no session id is ever fabricated.

Spec backlink: pln-the-emitter-turns-a-plan-spine-d08dda § C5.
"""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import emission_receipt as emission_receipt_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.op import (
    _dispatch_emit,
    emission_receipt_path,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_em_brief import raw_ask_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_op import _write_fixture_plan
from coordinator_core.session.core import (
    SESSION_ENV_PRECEDENCE,
    canonical_session_env_value,
)

pytestmark = pytest.mark.complete

_RECEIPT_KEYS = {"sha256", "session_id", "emitted_at", "plan", "findings", "landing_markers"}


@pytest.fixture(autouse=True)
def _no_emitting_host(monkeypatch):
    """`emit_host` is written only when the calling session's host resolves; these tests pin the other keys."""
    monkeypatch.setattr(emission_receipt_module, "_emitting_host", lambda: None)


def _emit(tmp_path, **extra):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    params = {"plan_path": str(plan_path), "output_path": str(output_path)}
    params.update(extra)
    return _dispatch_emit(params), output_path, plan_path


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


def test_receipt_is_written_beside_the_script_with_the_contract_keys(tmp_path):
    result, output_path, plan_path = _emit(tmp_path, session_id="sess-abc")

    receipt_path = emission_receipt_path(output_path.resolve())
    assert receipt_path.name == "emitted.mjs.emitted.json"
    assert receipt_path.parent == output_path.resolve().parent
    assert receipt_path.is_file()
    assert result["receipt"] == str(receipt_path)

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert set(receipt) == _RECEIPT_KEYS
    assert receipt["plan"] == plan_path.name
    assert receipt["session_id"] == "sess-abc"
    # isoformat(timespec="seconds") -- no sub-second component, no offset.
    assert len(receipt["emitted_at"]) == len("2026-09-17T12:34:56")
    assert receipt["emitted_at"][10] == "T"


def test_receipt_is_serialised_the_way_the_other_producer_serialises_it(tmp_path):
    """Sorted keys, two-space indent, one trailing newline -- byte-identical to
    DoE's wrapper, so a diff between two routes' receipts is content-only."""
    _result, output_path, _plan_path = _emit(tmp_path)

    raw = emission_receipt_path(output_path.resolve()).read_text(encoding="utf-8")

    assert raw.endswith("}\n")
    parsed = json.loads(raw)
    assert raw == json.dumps(parsed, indent=2, sort_keys=True) + "\n"


def test_receipt_sha256_matches_the_script_bytes_on_disk(tmp_path):
    import hashlib

    _result, output_path, _plan_path = _emit(tmp_path)

    receipt = json.loads(
        emission_receipt_path(output_path.resolve()).read_text(encoding="utf-8")
    )
    expected = hashlib.sha256(output_path.read_bytes()).hexdigest()

    assert receipt["sha256"] == expected


def test_receipt_records_plan_body_sha_and_repo_relative_plan_path(tmp_path):
    from coordinator_core.frontmatter.primitives import canonical_body_sha

    (tmp_path / ".git").mkdir()
    _result, output_path, plan_path = _emit(tmp_path)

    receipt = _receipt_of(output_path)
    assert receipt["plan_body_sha"] == canonical_body_sha(plan_path.read_text(encoding="utf-8"))
    assert receipt["plan_relpath"] == plan_path.resolve().relative_to(tmp_path.resolve()).as_posix()
    assert set(receipt) == _RECEIPT_KEYS | {"plan_body_sha", "plan_relpath"}


def test_receipt_omits_plan_keys_outside_a_git_checkout(tmp_path):
    _result, output_path, _plan_path = _emit(tmp_path)

    receipt = _receipt_of(output_path)
    assert "plan_body_sha" not in receipt
    assert "plan_relpath" not in receipt


def test_plan_body_sha_changes_when_the_plan_body_is_amended(tmp_path):
    (tmp_path / ".git").mkdir()
    _result, output_path, plan_path = _emit(tmp_path)
    before = _receipt_of(output_path)["plan_body_sha"]

    plan_path.write_text(plan_path.read_text(encoding="utf-8") + "\namended\n", encoding="utf-8")
    _dispatch_emit(
        {"plan_path": str(plan_path), "output_path": str(output_path), "force": True}
    )

    assert _receipt_of(output_path)["plan_body_sha"] != before


# ---------------------------------------------------------------------------
# Session id -- taken, never minted
# ---------------------------------------------------------------------------


def _clear_session_env(monkeypatch):
    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)


def _receipt_of(output_path):
    return json.loads(
        emission_receipt_path(output_path.resolve()).read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("var", SESSION_ENV_PRECEDENCE)
def test_session_id_resolves_through_every_canonical_tier(tmp_path, monkeypatch, var):
    """Each tier of the fleet-canonical ladder, not just one.

    `CLAUDE_CODE_SESSION_ID` is the tier actually populated on a Claude Code
    host, and a `CLAUDE_SESSION_ID`-only read skipped it -- writing an empty
    session_id that the fire gate then refused.

    Native-vendor tiers (CODEX_THREAD_ID, ...) carry an opaque id the engine
    namespaces to a deterministic UUID (`canonical_session_env_value`); the
    receipt records that engine identity, not the raw slot value.
    """
    _clear_session_env(monkeypatch)
    raw = f"sess-via-{var}"
    monkeypatch.setenv(var, raw)

    _result, output_path, _plan_path = _emit(tmp_path)

    assert _receipt_of(output_path)["session_id"] == canonical_session_env_value(
        var, raw
    )


def test_the_canonical_tiers_are_ordered_as_the_resolver_orders_them(
    tmp_path, monkeypatch
):
    _clear_session_env(monkeypatch)
    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.setenv(var, f"sess-via-{var}")

    _result, output_path, _plan_path = _emit(tmp_path)

    assert (
        _receipt_of(output_path)["session_id"]
        == f"sess-via-{SESSION_ENV_PRECEDENCE[0]}"
    )


def test_an_explicit_param_wins_over_the_environment(tmp_path, monkeypatch):
    _clear_session_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-from-env")

    _result, output_path, _plan_path = _emit(tmp_path, session_id="sess-explicit")

    assert _receipt_of(output_path)["session_id"] == "sess-explicit"


def test_session_id_is_empty_and_never_fabricated_when_nothing_names_one(
    tmp_path, monkeypatch
):
    """A phantom id attributes an emission to a session that never ran -- the
    exact false attribution the receipt exists to prevent."""
    _clear_session_env(monkeypatch)

    _result, output_path, _plan_path = _emit(tmp_path)

    assert _receipt_of(output_path)["session_id"] == ""


# ---------------------------------------------------------------------------
# Best-effort: the script is the deliverable
# ---------------------------------------------------------------------------


def test_emit_succeeds_with_the_same_verdict_when_the_receipt_cannot_be_written(
    tmp_path, capsys
):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    # A DIRECTORY sitting exactly where the sidecar goes: write_text() raises,
    # and the emit must be unaffected.
    (tmp_path / "emitted.mjs.emitted.json").mkdir()

    result = _dispatch_emit(
        {"plan_path": str(plan_path), "output_path": str(output_path)}
    )

    assert result["ok"] is True
    assert result["error_count"] == 0
    assert result["path"] == str(output_path.resolve())
    assert output_path.is_file()
    assert output_path.read_text(encoding="utf-8")
    assert result["receipt"] is None
    assert "provenance receipt" in capsys.readouterr().err


def test_a_monkeypatched_receipt_failure_never_fails_the_emit(tmp_path, capsys):
    def _explode(receipt_path, data):
        raise OSError("simulated digest failure")

    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(emission_receipt_module, "atomic_write_bytes", _explode)
        result = _dispatch_emit(
            {"plan_path": str(plan_path), "output_path": str(output_path)}
        )

    assert result["ok"] is True
    assert result["receipt"] is None
    assert output_path.is_file()
    assert not emission_receipt_path(output_path.resolve()).exists()
    assert "simulated digest failure" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# force re-stamps
# ---------------------------------------------------------------------------


def test_force_overwrite_restamps_the_receipt_to_the_new_bytes(tmp_path):
    import hashlib

    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    output_path.write_text("// a peer's emission", encoding="utf-8", newline="")
    receipt_path = emission_receipt_path(output_path.resolve())
    receipt_path.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(b"// a peer's emission").hexdigest(),
                "session_id": "sess-peer",
                "emitted_at": "2026-09-16T09:00:00",
                "plan": plan_path.name,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    stale_sha = json.loads(receipt_path.read_text(encoding="utf-8"))["sha256"]

    result = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
            "force": True,
            "session_id": "sess-ours",
        }
    )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert result["receipt"] == str(receipt_path)
    assert receipt["sha256"] != stale_sha
    assert receipt["sha256"] == hashlib.sha256(output_path.read_bytes()).hexdigest()
    assert receipt["session_id"] == "sess-ours"
    assert set(receipt) == _RECEIPT_KEYS


# ---------------------------------------------------------------------------
# sizing_path and serves
# ---------------------------------------------------------------------------

_SIZING = {
    "requirement_register": {
        "rows": [
            {"id": "R1", "anchor": "relayed", "status": "open"},
            {"id": "R2", "origin": "ask", "status": "open", "pm_turn": 7},
            {"id": "R3", "anchor": "relayed", "status": "met"},
            {"id": "R4", "anchor": "plan-row:C1", "status": "open"},
        ]
    }
}


def test_a_sizing_receipt_lists_unmet_ask_and_relayed_rows_and_not_met_or_plan_rows():
    extras = op_module._served_ask_receipt_extras("state/sizings/2026-12/x.yaml", _SIZING, None)

    assert extras["sizing_path"] == "state/sizings/2026-12/x.yaml"
    assert extras["serves"]["ask_rows"] == ["R1", "R2"]


def test_a_relayed_first_row_records_a_null_pm_turn_not_a_later_rows_turn():
    assert op_module._served_ask_receipt_extras("s.yaml", _SIZING, None)["serves"]["pm_turn"] is None


def test_the_first_served_rows_pm_turn_is_recorded():
    doc = {"requirement_register": {"rows": [{"id": "R9", "origin": "ask", "status": "open", "pm_turn": 4}]}}

    assert op_module._served_ask_receipt_extras("s.yaml", doc, None)["serves"] == {"ask_rows": ["R9"], "pm_turn": 4}


def test_a_sizing_with_no_register_serves_nothing_but_still_names_the_path():
    extras = op_module._served_ask_receipt_extras("s.yaml", {}, None)

    assert extras == {"sizing_path": "s.yaml", "serves": {"ask_rows": [], "pm_turn": None}}


def test_a_raw_ask_omits_sizing_path_and_records_the_recorded_pm_turn():
    extras = op_module._served_ask_receipt_extras(None, None, 12)

    assert extras == {"serves": {"ask_rows": [], "pm_turn": 12}}


def test_a_raw_ask_emit_writes_serves_without_sizing_path_into_the_receipt(raw_ask_repo):
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_em_brief import _emit as _emit_ask

    result = _emit_ask(raw_ask_repo)

    receipt = json.loads(open(result["receipt"], encoding="utf-8").read())
    assert "sizing_path" not in receipt
    assert receipt["serves"] == {"ask_rows": [], "pm_turn": None}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
