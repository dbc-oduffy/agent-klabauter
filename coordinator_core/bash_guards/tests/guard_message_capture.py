"""coordinator_core.bash_guards.tests.guard_message_capture -- direct
per-guard capture seam over `dispatch.GuardEntry.fn`.

Spec backlink: pln-runtime-measured-message-size--0669ac,
chunk C1, § Problem's "Correction: the capture seam must attribute bytes,
and cannot short-circuit."

Why this seam exists and not a sibling of `dispatch._decision`:
`dispatch.evaluate_payload_json`'s loop returns the first non-`None`
envelope with neither `entry.name` nor `entry.band` attached, and the loop
short-circuits -- on any input where a `CONFINEMENT_DENY` guard fires,
every `ADVISORY_REWRITE` guard registered after it in the chain is never
evaluated, so its message bytes are unmeasurable for that input (verified
live: `git commit --no-verify -m "msg"` fires both `no-verify`
(CONFINEMENT_DENY, deny) and `git-commit-safe-commit-advise`
(ADVISORY_REWRITE, allow+advisory) -- `evaluate_payload_json` would only
ever surface the first). This module invokes every `GuardEntry.fn` in the
chain unconditionally, attributing `(guard_name, band, envelope)` per cell,
modeled on `_guard_coverage.py`'s "invoke the shipped function directly"
shape (`MEASURERS`/`measure_all`), not on `evaluate_payload_json`'s
first-non-None-wins loop.

Negative spec: this module does not change, wrap, or reimplement
`dispatch.evaluate_payload_json` or `dispatch._decision` -- both stay
untouched, and every existing caller of either is unaffected. It does not
classify prose bytes, exempt spans, or bands into a corpus (C2/C3); it only
captures.

===========================================================================
AC-6 (chunk C6, docs/plans/2026-08-13-guard-messages-stop-handing-agents-
the-keys.md) -- annotate_deny routed INTO this seam
===========================================================================
Before this chunk, this module invoked only `GuardEntry.fn()` -- never
`guard_unlock_sentinel.annotate_deny`, the ONE seam (see that function's own
docstring) both `evaluate_payload_json` and `write_guards.engine.evaluate`
route every genuine hard-deny envelope through before returning it. That
made `annotate_deny`'s own rendered text architecturally invisible to the
register lint (`message_register`, driven off this module's `capture_one_
guard`/`capture_all_guards` via `guard_message_corpus.py`): B1-B7 have never
seen the unlock block for any guard, on any input, ever -- the component
that most needs the register (it renders the ONE remaining place the wiki/
doc pointer legitimately appears, per AC-2) was the one it could not reach.

`_maybe_annotate_deny` below mirrors `dispatch.py`'s own gating -- ONLY the
text-composition half, never the one-shot SENTINEL-CONSUME half:

  - Mirrored (read-only, side-effect-free): `_is_hard_deny_envelope`
    (`permissionDecision == "deny"`) -- the one predicate `dispatch.py`'s own
    loop gates annotation on (every deny is annotated; sentinel eligibility
    gates only the consume), with `payload` threaded through.
  - Deliberately NOT mirrored: `dispatch._consume_unlock` (unlinks a real
    on-disk sentinel file keyed to `(session_id, guard_name)`). This seam's
    callers (`guard_message_corpus.py`'s ~150+ corpus cells) mint a FRESH
    random `session_id` per fire (module docstring's own per-cell isolation
    note), so a real match is already all-but-impossible -- but calling
    `_consume_unlock` here would still be a live filesystem side effect this
    read-only capture seam must never have, and firing THROUGH the unlock-
    granted branch (which SKIPS the deny and lets the chain continue,
    consuming a sentinel that might exist for a concurrent real session) is
    categorically the wrong behavior for a text-capture harness. This seam
    therefore always renders the deny-plus-annotation text a genuinely
    UNGRANTED firing would produce -- the one shape every real subagent-
    audience/EM-audience deny in production actually takes, and the one
    `message_register` needs to see.

`agent_id` threads through from the fired `payload` (mirroring `dispatch.
py`'s own `payload.get("agent_id") or ""` read) so a row that sets
`_EXECUTOR_IDENTITY`/`_REVIEWER_IDENTITY` (subagent-audience) renders the
terse (suppressed) form, and a row with no identity (EM-audience, the
default for every row not explicitly identity-gated) renders the unlock
block -- exactly the audience split `annotate_deny` itself implements, now
finally reachable from this seam.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards._helpers import (
    _resolve_override_keys_doc_display as _override_keys_doc_display,
)
from coordinator_core.bash_guards._platform_verdict import (
    resolve_host_is_windows as _resolve_host_is_windows_public,
)
from coordinator_core.session.guard_unlock_sentinel import annotate_deny as _annotate_unlock
from pathlib import Path
import pytest


@dataclass(frozen=True)
class GuardCapture:

    name: str
    band: dispatch.GuardBand
    envelope: Optional[Dict[str, Any]]


def _is_hard_deny_envelope(out: Optional[Dict[str, Any]]) -> bool:
    """Mirrors `dispatch.py`'s own inline predicate (same name, same
    isinstance discipline -- see AC-6 module-docstring section above):
    gated on the ENVELOPE's own `permissionDecision == "deny"`, never on
    `fail_closed` alone."""
    if not isinstance(out, dict):
        return False
    hso = out.get("hookSpecificOutput")
    return isinstance(hso, dict) and hso.get("permissionDecision") == "deny"


def _maybe_annotate_deny(
    entry_name: str,
    envelope: Optional[Dict[str, Any]],
    session_id: str,
    agent_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not _is_hard_deny_envelope(envelope):
        return envelope
    return _annotate_unlock(
        envelope,
        session_id,
        entry_name,
        _override_keys_doc_display(),
        agent_id=agent_id,
        payload=payload,
    )


def capture_all_guards(
    cmd: str,
    session_id: str,
    cwd: str,
    payload: Dict[str, Any],
    *,
    policy_file: Optional[str] = None,
    host_is_windows: Optional[bool] = None,
    only: Optional[str] = None,
) -> List[GuardCapture]:
    """Capture every guard in the chain, or only the entry named ``only``.

    Trap: each entry's ``fn`` is independent, and some probe host state (the
    revert guard walks every live session dir for peer claims, ~1s apiece); a
    caller that wants one guard must not pay for the rest.
    """
    effective_host_is_windows = _resolve_host_is_windows_public(host_is_windows)
    chain = dispatch._build_guard_chain(
        cmd=cmd,
        session_id=session_id,
        cwd=cwd,
        payload=payload,
        policy_file=policy_file,
        host_is_windows=effective_host_is_windows,
    )
    session_id = str(payload.get("session_id") or "")
    agent_id = str(payload.get("agent_id") or "")
    captures: List[GuardCapture] = []
    for entry in chain:
        if only is not None and entry.name != only:
            continue
        envelope = entry.fn()
        if envelope is not None and not isinstance(envelope, (dict, list)):
            envelope = dispatch._render_record(envelope, payload)
        envelope = _maybe_annotate_deny(
            entry.name, envelope, session_id, agent_id, payload
        )
        captures.append(GuardCapture(name=entry.name, band=entry.band, envelope=envelope))
    return captures


def capture_one_guard(
    guard_name: str,
    cmd: str,
    session_id: str,
    cwd: str,
    payload: Dict[str, Any],
    *,
    policy_file: Optional[str] = None,
    host_is_windows: Optional[bool] = None,
) -> GuardCapture:
    captures = capture_all_guards(
        cmd,
        session_id,
        cwd,
        payload,
        policy_file=policy_file,
        host_is_windows=host_is_windows,
        only=guard_name,
    )
    by_name = {c.name: c for c in captures}
    return by_name[guard_name]


def _bash_payload(command: str, session_id: str) -> Dict[str, Any]:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": session_id,
        "cwd": None,
    }


def test_seam_captures_a_firing_guard_with_name_band_envelope() -> None:
    """`no-verify` (CONFINEMENT_DENY) fires on a `--no-verify` commit and the
    seam attributes name/band alongside the envelope -- attribution
    `evaluate_payload_json`'s bare-envelope return never carries."""
    cmd = 'git commit --no-verify -m "msg"'
    sid = "guard-message-capture-firing"
    capture = capture_one_guard(
        "no-verify",
        cmd,
        sid,
        "/tmp",
        _bash_payload(cmd, sid),
        host_is_windows=False,
    )
    assert capture.name == "no-verify"
    assert capture.band == dispatch.GuardBand.CONFINEMENT_DENY
    assert capture.envelope is not None
    hso = capture.envelope["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "no-verify" not in hso


def test_seam_captures_a_non_firing_guard_as_none_envelope() -> None:
    cmd = "git status"
    sid = "guard-message-capture-nonfiring"
    capture = capture_one_guard(
        "no-verify",
        cmd,
        sid,
        "/tmp",
        _bash_payload(cmd, sid),
        host_is_windows=False,
    )
    assert capture.name == "no-verify"
    assert capture.band == dispatch.GuardBand.CONFINEMENT_DENY
    assert capture.envelope is None


def test_seam_captures_two_different_band_guards_on_the_same_input_no_short_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-short-circuit proof this chunk exists for: `git commit
    --no-verify -m "msg"` fires BOTH `no-verify` (CONFINEMENT_DENY, deny)
    and `git-commit-safe-commit-advise` (ADVISORY_REWRITE, allow+advisory)
    -- verified live against this tree before writing this assertion.
    `evaluate_payload_json`'s first-non-None-wins loop would only ever
    surface `no-verify` for this input, since it is registered first; this
    seam must surface both."""
    # The advisory's index probes run in the guard process's cwd when the
    # payload carries none; pin it to a non-repo dir so the cell never reads
    # the checkout's real (possibly peer-staged) index.
    monkeypatch.chdir(tmp_path)
    cmd = 'git commit --no-verify -m "msg"'
    sid = "guard-message-capture-no-short-circuit"
    captures = capture_all_guards(
        cmd,
        sid,
        "/tmp",
        _bash_payload(cmd, sid),
        host_is_windows=False,
    )
    by_name = {c.name: c for c in captures}

    deny = by_name["no-verify"]
    assert deny.band == dispatch.GuardBand.CONFINEMENT_DENY
    assert deny.envelope is not None
    assert deny.envelope["hookSpecificOutput"]["permissionDecision"] == "deny"

    advisory = by_name["git-commit-safe-commit-advise"]
    assert advisory.band == dispatch.GuardBand.ADVISORY_REWRITE
    assert advisory.envelope is not None
    assert advisory.envelope["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "additionalContext" in advisory.envelope["hookSpecificOutput"]

    assert deny.band != advisory.band


def test_seam_pins_host_is_windows_explicitly_per_cell() -> None:
    cmd = 'echo "=== facts ==="; pwd; whoami; git status; git rev-parse HEAD'
    sid_win = "guard-message-capture-host-windows"
    sid_mac = "guard-message-capture-host-mac"
    win_capture = capture_one_guard(
        "multiprobe-banner-rewrite",
        cmd,
        sid_win,
        "/tmp",
        _bash_payload(cmd, sid_win),
        host_is_windows=True,
    )
    mac_capture = capture_one_guard(
        "multiprobe-banner-rewrite",
        cmd,
        sid_mac,
        "/tmp",
        _bash_payload(cmd, sid_mac),
        host_is_windows=False,
    )
    assert win_capture.band == dispatch.GuardBand.ADVISORY_REWRITE
    assert mac_capture.band == dispatch.GuardBand.ADVISORY_REWRITE
    win_decision = (win_capture.envelope or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    mac_decision = (mac_capture.envelope or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    assert win_decision == "allow"
    assert mac_decision == "allow"
