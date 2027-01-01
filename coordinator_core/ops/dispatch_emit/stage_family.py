"""Per-stage model-family resolver for emitted workflow stages.

A stage names a family or names none; none means claude. A non-claude family
dispatches to the family-stage-runner agent, whose brief fields are built here.
No subprocess, no git. No default family exists on any agent or tier.
"""
from __future__ import annotations

import os
import sys
from typing import Optional, Sequence

from coordinator_core.codex_runner import sandbox_preflight

FAMILIES = ("claude", "codex", "grok", "agy", "mistral", "muse")
STAGES = ("size", "plan", "review", "write", "scout", "research", "other")
ROLES = ("scout", "research", "review")
FALLBACK = "claude"
FALLBACK_VERDICTS = ("BLOCKED", "FAILED")
RUNNER_AGENT = "coordinator:family-stage-runner"
_RESULT_KEYS = ("family", "stage", "exit_code", "output_path", "verdict")
# Optional so a runner that omits it still validates; stage_record records absence as null.
VENDOR_MODEL_KEY = "vendor_model"
# False on a family result whose vendor CLI invocation record does not show it produced the diff.
FAMILY_AUTHORED_KEY = "family_authored"


def resolve(value: Optional[str]) -> str:
    """Return the family for a stage's `family` value; None or empty is claude.

    Raises ValueError naming the closed set for any other value.
    """
    if value is None or value == "":
        return "claude"
    if not isinstance(value, str) or value not in FAMILIES:
        raise ValueError(
            f"unknown stage family {value!r}; expected one of {'|'.join(FAMILIES)}"
        )
    return value


def resolve_for_stage(value: Optional[str], stage: str, root: Optional[str] = None) -> tuple[str, Optional[str]]:
    """Return `(family, reason)` for a stage's `family` value; `reason` is None unless the family was rerouted.

    On win32 a `write` stage naming codex keeps codex only when `root` is in the proven-roots record; otherwise it
    is routed to `FALLBACK` with a reason naming the root and the prove command. Reads that record only; spawns
    nothing. Read-only stages keep codex. Raises ValueError as `resolve` does.
    """
    family = resolve(value)
    if family == "codex" and stage == "write" and sys.platform == "win32":
        if root is None or not sandbox_preflight.root_proven(root, root):
            named = os.path.abspath(root) if root is not None else "<no root given>"
            return FALLBACK, (
                f"codex write on win32 needs a proven sandbox root and {named} is not proven; fallback to "
                f"{FALLBACK}; prove it with `{sandbox_preflight.PROVE_COMMAND} {named}`"
            )
    return family, None


def runner_agent(family: Optional[str]) -> Optional[str]:
    """Return the agent type a stage dispatches to, or None when it stays claude."""
    return None if resolve(family) == "claude" else RUNNER_AGENT


SESSION_ID_FLAG = "--session-id"
RUN_ID_TOKEN = "<run-id>"
FRESH_INVOKE_LINE = (
    "fresh: invoke the vendor CLI in this run; a receipt this run's invocation did not "
    "produce is reported BLOCKED, never reused"
)
# Enforced by `codex_runner.grok._build_env`, not by this prose: every env name the first
# clause lists must be one that function forwards (pinned by test_stage_family).
SIGN_IN_LINE = (
    "sign_in: inherit the parent USERPROFILE, HOME, APPDATA, LOCALAPPDATA and GROK_HOME "
    "when set; a cleaned env that drops them fails the stage; never pass an API key"
)
VENDOR_MODEL_LINE = (
    f"report: set `{VENDOR_MODEL_KEY}` in your result to the model id the vendor CLI printed in its "
    "own output, else the value after `--model`/`-m` in the argv you invoked; null when neither names one"
)


def family_scratch_dir(row_id: str, run_id: Optional[str] = None) -> str:
    """Return the run-scoped output dir for a family row: `scratch/family-stage/<run>/<row>`.

    `run_id` None yields `RUN_ID_TOKEN`, which the ask composer replaces once the run id exists.
    """
    return f"scratch/family-stage/{run_id or RUN_ID_TOKEN}/{row_id}"


def runner_brief(
    family: str,
    stage: str,
    prompt_path: str,
    scratch_dir: str,
    writes: Optional[Sequence[str]] = None,
) -> str:
    """Return the stage brief naming the fields family-stage-runner reads.

    `stage` is one of `STAGES`. `scratch_dir` must sit under
    `scratch/`. A write stage must declare at least one write path.
    """
    fam = resolve(family)
    if stage not in STAGES:
        raise ValueError(
            f"unknown stage {stage!r}; expected one of {'|'.join(STAGES)}"
        )
    scratch = scratch_dir.replace("\\", "/").strip()
    if not (scratch == "scratch" or scratch.startswith("scratch/")):
        raise ValueError(f"scratch_dir {scratch_dir!r} must be under scratch/")
    paths = [p for p in (writes or ()) if p]
    if stage == "write" and not paths:
        raise ValueError("a write stage must declare its write paths")
    lines = [
        f"family: {fam}",
        f"stage: {stage}",
        f"prompt: {prompt_path}",
        f"scratch: {scratch}",
        FRESH_INVOKE_LINE,
        SIGN_IN_LINE,
        VENDOR_MODEL_LINE,
    ]
    if stage == "write":
        lines.append("writes:")
        lines.extend(f"  - {p}" for p in paths)
    return "\n".join(lines) + "\n"


def _checked(label: str, result: dict) -> dict:
    if not isinstance(result, dict):
        raise ValueError(f"{label} result must be a dict")
    missing = [k for k in _RESULT_KEYS if k not in result]
    if missing:
        raise ValueError(f"{label} result lacks required keys: {', '.join(missing)}")
    return result


def _family_attempt(result: dict) -> dict:
    """Copy a family result with `vendor_model` always present: a non-blank string, else None."""
    raw = result.get(VENDOR_MODEL_KEY)
    if raw is not None and not isinstance(raw, str):
        raise ValueError(f"family result {VENDOR_MODEL_KEY} must be a string or null")
    model = raw.strip() if raw else None
    return {**result, VENDOR_MODEL_KEY: model or None}


def stage_record(
    role: str,
    family_result: dict,
    fallback_result: Optional[dict] = None,
) -> dict:
    """Return the stage record keeping the family attempt and any claude fallback.

    Each result carries the family-stage-result required keys. A BLOCKED or
    FAILED family result must carry `blocked_reason`. The fallback result is
    appended as its own entry tagged `fallback_for: <family>`; `reported_family`
    is then claude, never the family that failed. A fallback beside an OK or
    WARN family result is refused. The family attempt carries `vendor_model`
    (the vendor CLI's model id, null when unreported); the fallback attempt
    keeps its own `model` and never takes the vendor's.
    """
    if role not in ROLES:
        raise ValueError(f"unknown stage role {role!r}; expected one of {'|'.join(ROLES)}")
    fam = _family_attempt(_checked("family", family_result))
    failed = fam["verdict"] in FALLBACK_VERDICTS
    if failed and not fam.get("blocked_reason"):
        raise ValueError(
            f"a {fam['verdict']} family result must carry blocked_reason"
        )
    if fallback_result is None:
        return {
            "stage_role": role,
            "attempts": [fam],
            "reported_family": fam["family"],
        }
    if not failed:
        raise ValueError(
            f"fallback result given beside a {fam['verdict']} family result; "
            f"fallback runs only on {'|'.join(FALLBACK_VERDICTS)}"
        )
    fb = _checked("fallback", fallback_result)
    if fb["family"] != FALLBACK:
        raise ValueError(f"fallback result family must be {FALLBACK}, got {fb['family']!r}")
    return {
        "stage_role": role,
        "attempts": [fam, {**fb, "fallback_for": fam["family"]}],
        "reported_family": FALLBACK,
    }
