"""The composed verify judge names the run plan's evidence sidecar, and a caller-supplied run base replaces HEAD."""

from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _JUDGE_KW
import pytest

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_EVIDENCE_JS = "'.evidence.yaml'"


def _script(monkeypatch, **extra) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    monkeypatch.setattr(ask_compose, "head_sha", lambda _root: "h" * 40)
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **_JUDGE_KW,
        **extra,
    )


def test_the_verify_prompt_names_the_plans_evidence_sidecar(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    verify = script.index("label: 'verify'")
    assert "row_evidence: " in script
    assert script.count(_EVIDENCE_JS) >= 1
    assert "EVIDENCE_PATH_SLOT_X" not in script
    assert "PLAN_PATH_SLOT_X" not in script
    # One script serves a fresh and a resume_ledger gate: both bind _planRel before the one verify call.
    assert script.index("_planRel = _gate.resume_ledger.plan") < verify
    # The sidecar is named once, in the shared verdict text the verify leg rules through.
    assert script.count("row_evidence: ") == 1
    defined = re.search(r"const _verdictText ?= ?\(\) ?=> ?", script)
    assert defined
    verdict = _balanced(script, defined.end(), "()")
    assert _EVIDENCE_JS in verdict[verdict.index("row_evidence: ") :][:200]
    call = script[:verify]
    assert "_verdictText()" in call[call.rindex("agent(") :]


def test_without_a_caller_base_the_base_is_head(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "h" * 40 in script


def test_the_executed_run_base_is_the_staged_manifests_head_sha_and_no_agent_reads_head(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "label: 'run-base'" not in script and "rev-parse HEAD" not in script
    assert "_runBase = /^[0-9a-f]{40}$/.test(String(_manifest?.head_sha ?? '')) ? _manifest.head_sha : '';" in script
    assert script.index("_runBase = /^[0-9a-f]{40}$/") < script.index("phase(" + repr(ask_compose._emit._EXECUTE_PHASE_TITLE))


def test_a_caller_run_base_is_the_only_base(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch, run_base_sha="a" * 40)
    assert "a" * 40 in script
    # The judged-work identity records the checkout's HEAD beside the base; that field is not a base.
    assert "h" * 40 not in re.sub(r'"head":\s*"h{40}"', "", script)


def test_the_worker_reply_receipt_reaches_every_dispatch_and_the_terminal_result(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    # Every actual dispatch inside _runRowInner captures the returned original before checkpoint
    # handling, reroute, scope widening, family normalization or status re-ask can replace it.
    assert script.count("result = _captureWork(id, await run());") == 3  # initial, continuation, widened retry
    assert script.count("result = _captureWork(id, await reroute());") == 1  # reroute after refusal
    # A status-only re-ask updates the status of its originating work attempt; the empty/BLOCKED
    # re-ask fallback grades PARTIAL on the same attempt; the final status binds it otherwise.
    assert script.count("_bindWorkStatus(id, _re, true);") == 1
    assert script.count("_bindWorkStatus(id, result, true);") == 1
    assert script.count("_bindWorkStatus(id, result, false);") == 1
    # The terminal result carries the labeled data field no verdict or credit computation parses.
    assert script.count("worker_replies: _workerRepliesResult()") == 1
    assert script.count("worker_evidence: _workerEvidence()") == 1
    assert "reply_quote" in script and "stage_created" in script
    assert script.count("no worker reply receipt captured") == 2  # undefined map and empty map
    # The folded ledger charter documents how to read the receipt.
    assert "attempt receipt" in script
    # The bounded evidence clause rides the shared verify prompt (criterion-judge and fallback).
    assert "Worker-reply evidence, engine-computed data" in script
    assert "Worker-reply evidence: no executor row ran." in script


def _balanced(script: str, start: int, pair: str) -> str:
    """``script`` from ``start`` through the close of the first ``pair`` opened at or after it; quotes are honoured."""
    opener, closer = pair
    depth = 0
    j = script.index(opener, start)
    in_str: str | None = None
    while True:
        c = script[j]
        if in_str:
            if c == "\\":
                j += 2
                continue
            if c == in_str:
                in_str = None
        elif c in "'\"":
            in_str = c
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return script[start : j + 1]
        j += 1


@pytest.mark.spawns_process
def test_capture_and_reask_bind_run_in_node(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import shutil
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _script(monkeypatch)
    cap_at = script.index("function _captureWork(id, v) {")
    bind_at = script.index("function _bindWorkStatus(id, result, reask) {")
    cap_fn, bind_fn = _balanced(script, cap_at, "{}"), _balanced(script, bind_at, "{}")
    prog = (
        "const _attemptN = {};\n"
        "const _workOriginal = {};\n"
        f"{cap_fn}\n{bind_fn}\n"
        "const out = {};\n"
        "_captureWork('C1', 'DONE: work\\nsecond line');\n"
        "out.first = JSON.parse(JSON.stringify(_workOriginal['C1']));\n"
        "_captureWork('C1', 'DONE: retry reply');\n"
        "out.second = JSON.parse(JSON.stringify(_workOriginal['C1']));\n"
        "_captureWork('C1', { family: true });\n"
        "out.third = JSON.parse(JSON.stringify(_workOriginal['C1']));\n"
        "_bindWorkStatus('C1', 'PARTIAL: the re-ask replaced the status only', true);\n"
        "out.reask = JSON.parse(JSON.stringify(_workOriginal['C1']));\n"
        "_bindWorkStatus('C1', 'DONE: a later status must not overwrite the bound attempt', false);\n"
        "out.after = JSON.parse(JSON.stringify(_workOriginal['C1']));\n"
        "_captureWork('C2', 'no status line in this reply');\n"
        "_bindWorkStatus('C2', 'no status line in this reply', false);\n"
        "out.nostatus = JSON.parse(JSON.stringify(_workOriginal['C2']));\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run([node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.splitlines()[-1])
    # The original is captured before anything can replace it.
    assert out["first"] == {"row": "C1", "attempt": 1, "text": "DONE: work\nsecond line", "status": None, "reask": False}
    # Each further dispatch (continuation, reroute, widened retry) replaces the attempt whole:
    # a newer attempt never borrows a superseded attempt's text or evidence.
    assert out["second"]["attempt"] == 2 and out["second"]["text"] == "DONE: retry reply"
    # A family result captures its native final text at the invocation boundary, pre-normalization.
    assert out["third"]["attempt"] == 3 and out["third"]["text"] == '{"family":true}'
    # A status-only re-ask updates the status of its originating attempt; the original text stands.
    assert out["reask"]["attempt"] == 3 and out["reask"]["text"] == '{"family":true}'
    assert out["reask"]["status"] == "PARTIAL" and out["reask"]["reask"] is True
    # The final bind never rewrites an attempt a re-ask already owns.
    assert out["after"] == out["reask"]
    # A reply with no status line binds no status.
    assert out["nostatus"]["status"] is None and out["nostatus"]["reask"] is False
