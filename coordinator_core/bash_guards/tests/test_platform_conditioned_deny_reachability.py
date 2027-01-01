"""Fail-closed guards keep their intended verdict through dispatch."""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards.dispatch import evaluate_payload_json
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.bash_guards.tests import guard_message_corpus as corpus
from coordinator_core.bash_guards.tests import test_confinement_deny_band_shape as band_shape

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


_MULTIPROBE_CONFIRMED_CMD = (
    'echo "=== SESSION FACTS ==="; git rev-parse --abbrev-ref HEAD; pwd; whoami'
)

_MULTIPROBE_UNRECOGNIZED_CMD = (
    'echo "=== facts $PWD ==="; pwd; whoami; curl -s http://example.com'
)

_PLUMBING_CONFIRMED_CMD = "find . -type f | head -n 5"
_PLUMBING_UNRECOGNIZED_CMD = "xargs -n1 stat | head -n 20"
_PLUMBING_SINGLE_PROCESS_CMD = "docker ps | head -n 20"


def _payload(command, cwd="/repo"):
    return json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "session_id": "sess1",
            "cwd": str(cwd),
        }
    )


def _decision(out):
    assert out is not None
    hso = out["hookSpecificOutput"]
    if "permissionDecision" not in hso:
        assert "updatedInput" in hso
        return "allow"
    return hso["permissionDecision"]


class TestMultiprobeBannerChainReachability:
    def test_fully_recognized_shape_windows_auto_rewrite_wins(self):
        out = evaluate_payload_json(
            _payload(_MULTIPROBE_CONFIRMED_CMD), host_is_windows=True
        )
        assert _decision(out) == "allow"
        assert "updatedInput" in out["hookSpecificOutput"]

    def test_unrecognized_shape_stays_silent(self):
        out = evaluate_payload_json(
            _payload(_MULTIPROBE_UNRECOGNIZED_CMD), host_is_windows=True
        )
        assert out is None

    def test_macos_leg_never_denies(self):
        out = evaluate_payload_json(
            _payload(_MULTIPROBE_CONFIRMED_CMD), host_is_windows=False
        )
        assert out is None or _decision(out) != "deny"


class TestPlumbingAndLoopsChainReachability:
    def test_fully_recognized_shape_windows_auto_rewrite_wins(self, tmp_path):
        (tmp_path / "a.txt").write_text("x", encoding="utf-8")
        out = evaluate_payload_json(
            _payload(_PLUMBING_CONFIRMED_CMD, tmp_path), host_is_windows=True
        )
        assert _decision(out) == "allow"
        assert "updatedInput" in out["hookSpecificOutput"]

    def test_unresolvable_find_root_is_not_rewritten(self, tmp_path):
        out = evaluate_payload_json(
            _payload(_PLUMBING_CONFIRMED_CMD, tmp_path / "absent"), host_is_windows=True
        )
        assert out is None

    def test_unrecognized_shape_stays_silent(self):
        out = evaluate_payload_json(
            _payload(_PLUMBING_UNRECOGNIZED_CMD), host_is_windows=True
        )
        assert out is None

    @pytest.mark.parametrize("host_is_windows", [True, False])
    def test_single_process_upstream_stays_silent(self, host_is_windows):
        out = evaluate_payload_json(
            _payload(_PLUMBING_SINGLE_PROCESS_CMD), host_is_windows=host_is_windows
        )
        assert out is None

    def test_macos_leg_never_denies(self, tmp_path):
        out = evaluate_payload_json(
            _payload(_PLUMBING_CONFIRMED_CMD, tmp_path), host_is_windows=False
        )
        assert out is None or _decision(out) != "deny"


_NO_FIRE_ROW_YET: frozenset = frozenset()
_CHAIN_SHADOWED: frozenset = frozenset()


def _fail_closed_entries():
    chain = dispatch._build_guard_chain(
        cmd="echo reachability-probe",
        session_id="reachability-probe",
        cwd="/tmp",
        payload={"tool_name": "Bash", "tool_input": {"command": "echo x"}},
        policy_file=None,
        host_is_windows=None,
    )
    return [e for e in chain if e.fail_closed]


def _fire_rows():
    rows = (
        corpus.CONFINEMENT_ROWS
        + corpus.PLATFORM_CONDITIONED_ROWS
        + band_shape._EXTRA_FIRING_ROWS
        + [
            corpus.CorpusRow(
                "refuse-unrecordable-detached-spawn",
                "refuse-unrecordable-detached-spawn-fire",
                "nohup $CMD &",
                True,
                dispatch.GuardBand.CONFINEMENT_DENY,
                False,
            ),
            corpus.CorpusRow(
                "block-doctrine-guard-lowering",
                "block-doctrine-guard-lowering-fire",
                "machine-local set coordinator.guard_level.guard-doctrine-surface-edits warn",
                True,
                dispatch.GuardBand.CONFINEMENT_DENY,
                False,
            ),
        ]
    )
    return {r.guard: r for r in rows if r.expected_speaker and r.row_id.endswith("-fire")}


def _verdict(out):
    if isinstance(out, dict):
        return out.get("hookSpecificOutput", {}).get("permissionDecision")
    return None


def _fire(row):
    """Return (isolated verdict, chain verdict) for one corpus fire row."""
    sid = "reachability-%s" % uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=corpus._neutral_scratch_parent()) as scratch:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("CLAUDE_CODE_SESSION_ID", sid)
            extra = dict(row.setup(Path(scratch), mp)) if row.setup else {}
            cmd = extra.pop(corpus._CMD_OVERRIDE_KEY, row.input)
            cwd = extra.pop(corpus._CWD_OVERRIDE_KEY, scratch)
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "session_id": sid,
                "cwd": cwd,
            }
            payload.update(extra)
            isolated = corpus.capture_one_guard(
                row.guard, cmd, sid, cwd, payload, host_is_windows=row.host_is_windows
            )
            chain_out = evaluate_payload_json(
                json.dumps(payload), host_is_windows=row.host_is_windows
            )
    return _verdict(envelope_of(isolated.envelope, "em")), _verdict(chain_out)


def test_fail_closed_enumeration_is_non_empty():
    assert _fail_closed_entries()


def test_every_fail_closed_guard_has_a_fire_row_or_a_ledger_entry():
    rows = _fire_rows()
    missing = {e.name for e in _fail_closed_entries() if e.name not in rows}
    assert missing == _NO_FIRE_ROW_YET


@pytest.mark.parametrize(
    "name",
    sorted(
        e.name
        for e in _fail_closed_entries()
        if e.name not in _NO_FIRE_ROW_YET and e.name not in _CHAIN_SHADOWED
    ),
)
def test_a_deny_the_guard_issues_survives_the_chain(name):
    isolated, via_chain = _fire(_fire_rows()[name])
    if name == "refuse-unrecordable-detached-spawn":
        assert isolated == "deny"
    if isolated != "deny":
        assert via_chain != "deny"
        return
    from coordinator_core import deny_registry

    if deny_registry.guard_deny_class(name, subagent=True) is None:
        # Off the PM allowlist (b17ec35251 ADVISORY_BY_RULING; DR-475, 307ea22403): the chain
        # demotes the guard's own deny to an advisory.
        assert via_chain != "deny", f"{name} is advisory by ruling but the chain denied"
        return
    assert via_chain == "deny", f"{name} denies in isolation but the chain returned {via_chain!r}"


def test_shadowed_ledger_names_only_live_fail_closed_guards():
    live = {e.name for e in _fail_closed_entries()}
    assert _CHAIN_SHADOWED <= live
