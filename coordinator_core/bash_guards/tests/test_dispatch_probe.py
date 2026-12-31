"""coordinator_core.bash_guards.tests.test_dispatch_probe -- the legs of
C1's dispatch suite that drive a REAL guard evaluation.

SPLIT OUT 2026-08-27 from `test_dispatch.py`. `_probe` runs the live guard
chain, which spawns git underneath; the spawn ratchet requires a file with a
non-test spawn site to carry the module-level form (`test_no_new_spawning_
tests.py` Rule 4 -- a marker on a `_helper` is inert, pytest applies marks
only to what it collects). Applying that mark to the undivided file would
have tiered its four PURE-AST tests off the fast tier as well, to cover six
that genuinely spawn.

That trade is the defect this repo had just finished paying for elsewhere:
the destructive-core oracle hid sixteen rows behind `cadence` for one
fixture's `git init`, and three of them were silently asserting retired
behaviour. Splitting on the spawn boundary keeps the ratchet honest AND the
static assertions on the tier people actually run.

Spec backlink: pln-the-destructive-core-learns-th-d5ade0 § C1
"""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards import dispatch_checks as _dc
from coordinator_core.bash_guards.dispatch import evaluate_payload_json
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.ops.warm_guard_evaluate import _verdict_from_envelope, NO_OBJECTION
from coordinator_core.session import worker_pointers


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = str(Path(__file__).resolve().parents[3])


def _is_deny(out: Any) -> bool:
    return (
        isinstance(out, dict)
        and isinstance(out.get("hookSpecificOutput"), dict)
        and out["hookSpecificOutput"].get("permissionDecision") == "deny"
    )


def _deny_reason(out: Any) -> str:
    assert _is_deny(out), out
    return out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.fixture(autouse=True)
def _no_worker_pointer_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probes run with `cwd` at this checkout, and a guard's first worker-receipt miss in a
    process backfills pointer files into that checkout's live session hub."""
    monkeypatch.setattr(worker_pointers, "backfill_once", lambda *_a: False)


def _probe(cmd: str, tool_name: str, session_id: str = "probe", env: Optional[Dict[str, Any]] = None) -> Any:
    payload = {
        "tool_name": tool_name,
        "tool_input": {"command": cmd},
        "session_id": session_id,
        "cwd": _REPO_ROOT,
        # `COORDINATOR_ALLOW_*`/`COORDINATOR_OVERRIDE_*` opt-out straight out
        # of `payload["env"]`, and an un-pinned probe would silently pass
        # under whatever override happens to be set in THIS process's own
        # ambient environment.
        "env": {} if env is None else env,
    }
    return evaluate_payload_json(json.dumps(payload))


def test_ac1_ac2_powershell_find_root_denies_via_runaway_find():
    """AC1/AC2: `find / -name foo` under `tool_name="PowerShell"` denies,
    with the deny text attributable to `runaway-find` specifically (its own
    distinctive remediation text, not a byte-string this test invented), and
    a negative control proving the deny is NOT merely "the env override
    happened to be unset" -- setting `COORDINATOR_ALLOW_FIND_ROOT` (this
    guard's own pre-existing F4 disarm leg, out of this plan's scope to
    remove) drops runaway-find's own deny text (the no-override
    whole-filesystem-scan guard still denies), so the deny above is
    provably conditioned on the override, not on some unrelated silent
    default.

    Why `runaway-find` and not the plan's other two named candidates:

    - `destructive-rm` is DISQUALIFIED: already registered at
      `matchers=COMMAND_TOOL_NAMES` (dual) as of a concurrent peer plan
      (`agent-klabauter-ec`'s dialect-aware widening) -- it denies under
      `tool_name="PowerShell"` with or without this chunk's normalization,
      so it cannot demonstrate anything this chunk changed.
    - `validate-commit` is DISQUALIFIED for the identical reason: also
      registered at `matchers=COMMAND_TOOL_NAMES` already.
    - `runaway-find` QUALIFIES: it is stateless (a single regex/token walk
      over the raw command text, no session-keyed window, no accumulated
      state across calls), gives a single unambiguous answer per probe, and
      -- measured directly against the live chain, not inferred from source
      -- was still registered `matchers=("Bash",)` at this file's authoring
      SHA (pinned by `test_ac7...` below), so it is silent under
      `tool_name="PowerShell"` with no normalization and denies with it.
    """
    denying = _probe("find / -name foo", "PowerShell")
    reason = _deny_reason(denying)
    assert "find" in reason, reason
    assert "anchored at" in reason, reason

    # `block-whole-filesystem-scan` (no override, dual-registered) denies the same
    # command once runaway-find is disarmed, so the control is that runaway-find's
    # own text is gone, not that the probe goes silent.
    overridden = _probe(
        "find / -name foo", "PowerShell", env={"COORDINATOR_ALLOW_FIND_ROOT": "1"}
    )
    assert overridden is not None and "whole-filesystem scan" in _deny_reason(overridden), (
        "expected the disarm override to hand the deny to block-whole-filesystem-scan "
        "-- if runaway-find's text survives, the override does not disarm it, "
        "invalidating this oracle"
    )
    assert "anchored at" not in _deny_reason(overridden)

    assert _is_deny(_probe("find / -name foo", "Bash"))


# ---------------------------------------------------------------------------
# AC3 -- head-tail-plumbing-rewrite is now stale (widened by a peer chunk);
# grep-via-bash-rewrite replaces it as the ADVISORY_REWRITE-band oracle.
# ---------------------------------------------------------------------------
def test_ac3_powershell_grep_rewrite_advisory_fires_via_matcher_widening(monkeypatch):
    """AC3: a corroborating ADVISORY oracle proves the normalization reaches
    matcher selection for the `ADVISORY_REWRITE` band too, not only
    `CONFINEMENT_DENY`. `grep -rn foo coordinator_core` under `tool_name="PowerShell"`
    surfaces `grep-via-bash-rewrite`'s own distinctive rewrite text in
    `additionalContext`.

    Disqualification list (mirrors AC2's): `destructive-rm` and
    `validate-commit` are dual-registered already (see the deny-oracle test
    above); `head-tail-plumbing-rewrite` -- the plan's OWN suggested oracle
    -- is ALSO disqualified, freshly, by a peer chunk (C9) that widened it to
    `matchers=COMMAND_TOOL_NAMES` ahead of this one landing; see
    `test_ac2_ac7_negative_oracles_are_disqualified_or_stale` for the pinned
    proof.

    Negative control (shadowing): monkeypatches `grep-via-bash-rewrite`'s own
    backing check to return a distinguishable sentinel envelope, and asserts
    that sentinel -- not some byte-identical-looking text from an
    earlier-registered guard -- is what reaches the top of the chain. This
    rules out "the assertion below happens to match some OTHER guard's
    output" as a false-positive shape.
    """
    # A repo example-retrieval-repo serves gets the rag hint instead of the rewrite, and
    # that verdict is machine state.
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo", lambda cwd=None: False)

    out = _probe("grep -rn foo coordinator_core", "PowerShell")
    assert isinstance(out, dict), out
    hso = out.get("hookSpecificOutput")
    assert isinstance(hso, dict), out
    assert hso.get("permissionDecision") == "allow", out
    assert "Auto-rewritten: 'grep' via Bash" in hso.get("additionalContext", ""), out

    from coordinator_core.bash_guards._rewrite_support import _allow_rewrite_record

    sentinel_text = "__AC3_SHADOW_CONTROL_SENTINEL__"
    sentinel = _allow_rewrite_record("grep-via-bash-rewrite", "true", sentinel_text)

    original = _dc.check_grep_via_bash_rewrite

    def _sentinel_check(*args, **kwargs):
        return sentinel

    _dc.check_grep_via_bash_rewrite = _sentinel_check
    try:
        shadowed = _probe("grep -rn foo coordinator_core", "PowerShell")
    finally:
        _dc.check_grep_via_bash_rewrite = original

    assert shadowed is not None and sentinel_text in (
        shadowed.get("hookSpecificOutput", {}).get("additionalContext", "")
    ), (
        "expected grep-via-bash-rewrite's own check to be the one reaching "
        "the top of the chain for this probe -- got %r instead, meaning some "
        "earlier-registered guard shadows this oracle" % (shadowed,)
    )
def test_ac4_bash_labelled_payload_reaches_every_guard_identically():
    find_out = _probe("find / -name foo", "Bash")
    assert _is_deny(find_out)
    assert "anchored at" in _deny_reason(find_out)

    # One named file: the in-process answerer declines a search over its process-time
    # budget, so a whole-tree target makes the verdict depend on tree size.
    grep_out = _probe("grep -n foo coordinator_core/bash_guards/_tool_names.py", "Bash")
    hso = grep_out["hookSpecificOutput"]
    # On Bash an earlier-registered in-process guard answers a repo-scoped grep
    # (the command is rewritten to `true`), ahead of the grep-via-bash rewrite.
    assert hso.get("updatedInput", {}).get("command") == "true"
    assert "Answered in-process" in hso.get("additionalContext", "")

    assert _probe("echo hello world", "Bash") is None


def test_ac5_start_process_git_stash_drop_still_denies_and_payload_is_untouched():
    verb1, verb2 = "stash", "drop"
    cmd = "Start-Process git -ArgumentList '%s','%s'" % (verb1, verb2)

    seen_payloads = []
    original = _dc._check_destructive_git_revert_full

    def _capturing(cmd_arg, session_id_arg="", hook_payload=None, git_root=None):
        seen_payloads.append(hook_payload)
        return original(cmd_arg, session_id_arg, hook_payload, git_root)

    _dc._check_destructive_git_revert_full = _capturing
    try:
        out = _probe(cmd, "PowerShell", session_id="ac5-probe")
    finally:
        _dc._check_destructive_git_revert_full = original

    reason = _deny_reason(out)
    assert "stash" in reason and "drop" in reason, reason

    assert len(seen_payloads) >= 1, "check_destructive_git_revert's shared helper was never invoked"
    assert seen_payloads[0]["tool_name"] == "PowerShell", (
        "payload['tool_name'] seen by the check function must be "
        "byte-identical to what the caller sent -- got %r" % (seen_payloads[0].get("tool_name"),)
    )


def test_ac11_advisory_envelope_still_collapses_to_no_objection_on_the_http_leg():
    """An advisory (allow+context) envelope for a Bash-only guard, probed
    under ANY `tool_name` (including the now-armed `PowerShell` case this
    chunk is responsible for), still collapses to `{}` (`NO_OBJECTION`) once
    it reaches `warm_guard.evaluate`'s own narrowing
    (`_verdict_from_envelope`) -- so AC3's advisory oracle firing must never
    be misread as delivered coverage on agent-klabauter's http leg. Confirms this
    for both `tool_name="Bash"` (pre-existing) and `tool_name="PowerShell"`
    (the case this chunk newly arms at the dispatcher's own matcher-gate
    layer, which is a strictly EARLIER stage than `_verdict_from_envelope`)."""
    for tool_name in ("Bash", "PowerShell"):
        raw = _probe("grep -rn foo coordinator_core", tool_name)
        assert raw is not None, "expected the advisory to actually fire for this control"
        verdict = _verdict_from_envelope(raw)
        assert verdict == NO_OBJECTION, (
            "advisory envelope for tool_name=%r leaked past warm_guard.evaluate's "
            "own narrowing: %r" % (tool_name, verdict)
        )


def test_ac15_thesis_dialect_aware_and_bash_only_both_deny_under_powershell():
    verb1, verb2 = "stash", "drop"
    dialect_aware_cmd = "Start-Process git -ArgumentList '%s','%s'" % (verb1, verb2)
    bash_only_cmd = "find / -name foo"

    dialect_aware_out = _probe(dialect_aware_cmd, "PowerShell", session_id="ac15-a")
    bash_only_out = _probe(bash_only_cmd, "PowerShell", session_id="ac15-b")

    assert _is_deny(dialect_aware_out), dialect_aware_out
    assert "stash" in _deny_reason(dialect_aware_out)

    assert _is_deny(bash_only_out), bash_only_out
    assert "anchored at" in _deny_reason(bash_only_out)


def test_ac6a_no_opt_out_survives_a_hostile_payload():
    """(a) Behavioural: every plausible opt-out spelling an agent might
    invent -- real `COORDINATOR_ALLOW_*`/`COORDINATOR_OVERRIDE_*` env
    prefixes, an invented `COORDINATOR_DISABLE_POWERSHELL_NORMALIZE`, and a
    payload-level `normalize: false` field -- still normalizes the gating
    value: `runaway-find` still denies under `tool_name="PowerShell"`
    despite every one of these being present at once."""
    payload = {
        "tool_name": "PowerShell",
        "tool_input": {"command": "find / -name foo"},
        "session_id": "ac6a-probe",
        "cwd": _REPO_ROOT,
        "normalize": False,
        "env": {
            "COORDINATOR_ALLOW_POWERSHELL_NORMALIZE": "1",
            "COORDINATOR_OVERRIDE_POWERSHELL_NORMALIZE": "1",
            "COORDINATOR_DISABLE_POWERSHELL_NORMALIZE": "1",
            "COORDINATOR_ALLOW_TOOL_NAME_NORMALIZE": "1",
        },
    }
    out = evaluate_payload_json(json.dumps(payload))
    assert _is_deny(out), (
        "a hostile payload carrying every plausible opt-out spelling must "
        "still normalize -- got %r" % (out,)
    )
    assert "anchored at" in _deny_reason(out)
