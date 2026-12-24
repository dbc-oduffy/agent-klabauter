"""
coordinator_core.ops.apm_consult -- JSON-RPC "apm.consult": one read-only `coordinator:apm` consultation.

Verbs:
    submit {question, context_paths?, clears?} -> {consult_id, packet_ref}. Writes the question packet
        `state/run-evidence/<YYYY-MM>/<id>.md` under the repo root (`packet_ref`; the caller commits it) and
        `<paths.scratch_root>/apm-consult/<id>.request.json` (carrying the family resolved from the calling EM),
        spawns this module detached as the worker and returns at spawn.
    result {consult_id} -> {status: "pending"} | {status: "done", verdict, rationale, ruling_ref} | {status: "failed", error}.
    `clears` is [{text_sha256, ruling, plan?}]; `plan` scopes the clear to that plan path for any wording; a verdict with does_not_rewrite true records it as `clears:` frontmatter
    of the ruling memo (see rulings.detect).

The worker composes `codex_runner.workflow.run_agent(backend=<family>)` with the pinned agent type, a verdict
schema and the `read_only` option, so the turn carries no write-capable tool. The family is the calling EM's when
it has a read-only mode (claude, codex), else the first installed of those; never mistral; an unresolved family is refused. The model is
`family_model(family, "coordinator:apm")`. On a verdict the worker writes the ruling memo
`state/apm-rulings/<YYYY-MM>/<consult_id>.md` under the repo root (both months are the asked-on month); `ruling_ref` is its repo-relative path, the value
`plan.signoff` and `sizing.accept_exit_criterion` take with the verdict as `apm_ruling`. Self-registration:
importing this module registers the op.

Negative-spec:
    - No warp run, handoff or queue row is created; the only writes are under paths.scratch_root, the one question
      packet and the one ruling memo.
    - The packet carries no verdict and no machine path from `repo_root`, the session or an absolute context path.
    - The verdict is returned verbatim, including an APM "flag to the PM" verdict; nothing escalates.
    - No argv, flag, agent type, model or backend is accepted from the wire.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.session import record_homes
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.output_tree_layout import write_rel

SCRATCH_KEY = "paths.scratch_root"
CONSULT_DIRNAME = "apm-consult"
RULINGS_DIR = record_homes.home_rel("apm-rulings")
PACKET_DIR = record_homes.home_rel("run-evidence")
READ_ONLY_FAMILIES = ("claude", "codex")
_CONSULT_TIMEOUT_S = 1800
_STALE_GRACE_S = 300
_ID = re.compile(r"apm-[0-9a-f]{12}")
_TITLE_CAP = 80

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string"},
        "rationale": {"type": "string"},
        "does_not_rewrite": {"type": "boolean"},
    },
    "required": ["verdict", "rationale"],
    "additionalProperties": False,
}


def _consult_dir() -> Path:
    from coordinator_core import run_scratch

    root = run_scratch.configured(SCRATCH_KEY)
    if not root:
        raise CallerFacingValidationError(
            f"apm.consult: machine-local key {SCRATCH_KEY} is unset; set it before consulting the APM"
        )
    return Path(root) / CONSULT_DIRNAME


def _consult_id(params: dict) -> str:
    value = params.get("consult_id")
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise CallerFacingValidationError("apm.consult: result needs consult_id (as returned by submit)")
    return value


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _clears(params: dict) -> list:
    """The validated optional `clears` list: dicts of a 64-hex `text_sha256`, a non-empty `ruling` and an
    optional non-empty repo-relative `plan` path (a plan-scoped clear survives rewording of that plan)."""
    clears = params.get("clears", [])
    ok = isinstance(clears, list) and all(
        isinstance(c, dict) and {"text_sha256", "ruling"} <= set(c) <= {"text_sha256", "ruling", "plan"}
        and isinstance(c["text_sha256"], str) and _SHA256.fullmatch(c["text_sha256"])
        and isinstance(c["ruling"], str) and c["ruling"].strip()
        and (c.get("plan") is None or (isinstance(c["plan"], str) and c["plan"].strip()))
        for c in clears
    )
    if not ok:
        raise CallerFacingValidationError(
            "apm.consult: clears must be a list of {text_sha256 (64 lowercase hex), ruling (non-empty id), "
            "plan? (non-empty repo-relative plan path)}"
        )
    out = []
    for c in clears:
        entry = {"text_sha256": c["text_sha256"], "ruling": c["ruling"].strip()}
        if c.get("plan"):
            entry["plan"] = c["plan"].strip().replace("\\", "/")
        out.append(entry)
    return out


def _prompt(question: str, context_paths: list, clears: Optional[list] = None) -> str:
    lines = [
        "You are consulted read-only: answer the question, change nothing.",
        "Reply with a verdict and a rationale. The verdict is one line (it is cited as a single-line ruling); "
        "the rationale carries the reasoning. Where the question needs the human PM, say so in the verdict.",
        "",
        f"Question: {question}",
    ]
    if context_paths:
        lines += ["", "Files to read first:", *(f"- {path}" for path in context_paths)]
    if clears:
        lines += ["", "Set does_not_rewrite true only if the quoted sentence does not rewrite, relax or re-ask "
                  f"these rulings: {', '.join(c['ruling'] for c in clears)}; otherwise false."]
    return "\n".join(lines)


def _installed(family: str) -> bool:
    if family == "claude":
        return shutil.which("claude") is not None
    from coordinator_core.codex_runner.resolve import CodexUnavailable, resolve_codex

    try:
        resolve_codex()
    except CodexUnavailable:
        return False
    return True


def _apm_family(repo_root: Optional[Path]) -> str:
    """The family that runs this EM's APM: the calling EM's when it has a read-only mode, else the first installed one.

    A mistral, grok, agy or muse EM gets the first installed of READ_ONLY_FAMILIES; none installed is a typed
    refusal. An unresolved caller (no family) is a typed refusal and never falls back to a default family."""
    from coordinator_core.ops.dispatch_emit.em_family import em_family

    family = em_family(repo_root)
    if family is None:
        raise CallerFacingValidationError(
            "apm.consult: caller model family is unresolved (no registered EM session identifies a backend family); "
            "refusing rather than defaulting to a family"
        )
    if family in READ_ONLY_FAMILIES:
        return family
    for candidate in READ_ONLY_FAMILIES:
        if _installed(candidate):
            return candidate
    raise CallerFacingValidationError(
        f"apm.consult: no installed {' or '.join(READ_ONLY_FAMILIES)} CLI can run the APM read-only for this caller"
    )


def _packet_path(raw: str, repo_root: Path, scratch: Path) -> str:
    """`raw` as the tracked packet names it: never an absolute or home-relative machine path."""
    raw = os.path.expanduser(raw)
    flat = raw.replace("\\", "/")
    drive = re.match(r"[A-Za-z]:", flat)
    if not (drive or flat.startswith(("/", "~"))):
        return flat
    forms = {posixpath.normpath(flat)}
    if os.path.isabs(raw):
        forms.add(os.path.realpath(raw).replace("\\", "/"))
    fold = str.casefold if drive else str
    for base, prefix in ((repo_root, ""), (scratch, f"{SCRATCH_KEY}/")):
        for root in {posixpath.normpath(str(base).replace("\\", "/")), os.path.realpath(base).replace("\\", "/")}:
            head = root.rstrip("/") + "/"
            for form in forms:
                if fold(form).startswith(fold(head)):
                    return prefix + form[len(head):]
    return f"{posixpath.basename(posixpath.normpath(flat))} (outside the repo)"


def _utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _packet_rel(consult_id: str, asked_on: str) -> str:
    return write_rel(PACKET_DIR, f"{consult_id}.md", asked_on)


def _ruling_rel(consult_id: str, asked_on: str) -> str:
    """Filed by the asked-on month: the packet names this path before a ruling exists."""
    return write_rel(RULINGS_DIR, f"{consult_id}.md", asked_on)


def _write_packet(
    root: Path, scratch: Path, consult_id: str, family: str, question: str, context_paths: list, asked_on: str,
) -> Path:
    """Write the tracked record of what was asked, before the worker runs, and claim it."""
    title = " ".join(question.split())[:_TITLE_CAP]
    listed = "".join(f"- `{_packet_path(p, root, scratch)}`\n" for p in context_paths) or "- none\n"
    body = (
        f"# APM consult question — {title}\n\n"
        f"- Consult: `{consult_id}`\n"
        f"- Family: {family}\n"
        f"- Asked on: {asked_on}\n"
        f"- Ruling, once given: `{_ruling_rel(consult_id, asked_on)}`\n\n"
        f"## Question\n\n{question}\n\n"
        f"## Context paths\n\n{listed}"
    )
    target = root / _packet_rel(consult_id, asked_on)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8", newline="\n")
    declare_write(str(target))
    return target


def _submit(params: dict, repo_root: Optional[Path]) -> dict:
    question = params.get("question")
    if not isinstance(question, str) or not question.strip():
        raise CallerFacingValidationError("apm.consult: submit needs question (non-empty string)")
    context_paths = params.get("context_paths", [])
    if not isinstance(context_paths, list) or not all(isinstance(p, str) and p for p in context_paths):
        raise CallerFacingValidationError("apm.consult: context_paths must be a list of non-empty strings")
    clears = _clears(params)
    directory = _consult_dir()
    from coordinator_core.session.core import attributable_session_id

    session_id = attributable_session_id()
    if not session_id:
        raise CallerFacingValidationError("apm.consult: no session id resolvable for the caller; the turn is attributed to one")
    family = _apm_family(repo_root)
    consult_id = f"apm-{uuid.uuid4().hex[:12]}"
    asked_on = _utc_today()
    root = Path(repo_root) if repo_root else Path.cwd()
    from coordinator_core import run_scratch

    run_scratch.ensure_root_entry(directory, "ops.apm_consult")
    request = directory / f"{consult_id}.request.json"
    request.write_text(
        json.dumps({"consult_id": consult_id, "prompt": _prompt(question, context_paths, clears), "question": question,
                    "family": family, "repo_root": str(root), "parent_session_id": session_id, "clears": clears,
                    "asked_on": asked_on}),
        encoding="utf-8",
    )
    try:
        packet = _write_packet(root, directory.parent, consult_id, family, question, context_paths, asked_on)
    except OSError:
        request.unlink(missing_ok=True)
        raise
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    if not spawn_detached(str(root), str(Path(__file__).resolve()), [str(request)],
                          stderr_path=directory / f"{consult_id}.stderr.txt"):
        request.unlink(missing_ok=True)
        packet.unlink(missing_ok=True)
        raise RuntimeError(f"apm.consult: worker spawn failed for {consult_id}")
    return {"consult_id": consult_id, "packet_ref": _packet_rel(consult_id, asked_on)}


def _result(params: dict) -> dict:
    consult_id = _consult_id(params)
    directory = _consult_dir()
    answer = directory / f"{consult_id}.json"
    if not answer.is_file():
        request = directory / f"{consult_id}.request.json"
        if not request.is_file():
            raise CallerFacingValidationError(f"apm.consult: unknown consult_id {consult_id}")
        if time.time() - request.stat().st_mtime > _CONSULT_TIMEOUT_S + _STALE_GRACE_S:
            return {"status": "failed", "error": f"worker wrote no answer within {_CONSULT_TIMEOUT_S}s; see {consult_id}.stderr.txt"}
        return {"status": "pending"}
    return json.loads(answer.read_text(encoding="utf-8"))


@register_op("apm.consult")
def _apm_consult(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Ask `coordinator:apm` one read-only question without minting a run.

    Params: verb ("submit" | "result"); submit takes question and optional context_paths,
    result takes consult_id.
    Returns: submit -> {"consult_id", "packet_ref"}; result -> {"status": "pending"} or
    {"status": "done", "verdict", "rationale", "ruling_ref"} or {"status": "failed", "error"}.
    """
    p = params if isinstance(params, dict) else {}
    verb = p.get("verb")
    if verb == "submit":
        return _submit(p, repo_root)
    if verb == "result":
        return _result(p)
    raise CallerFacingValidationError("apm.consult: verb must be 'submit' or 'result'")


def _write_answer(path: Path, body: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body), encoding="utf-8")
    os.replace(tmp, path)


def _model_options(family: str, model: str) -> dict:
    from coordinator_core.codex_runner.workflow import _EXPLICIT_MODEL_KEY

    return {"model": model} if family == "claude" else {_EXPLICIT_MODEL_KEY[family]: model}


def _write_ruling(root: Path, request: dict, model: str, value: dict) -> str:
    """Write `state/apm-rulings/<YYYY-MM>/<consult_id>.md` and return its repo-relative POSIX path."""
    asked_on = request.get("asked_on") or _utc_today()
    rel = _ruling_rel(request["consult_id"], asked_on)
    title = " ".join(request["question"].split())[:_TITLE_CAP]
    clears = request.get("clears")
    front = (
        f"---\nclears: {json.dumps(clears)}\n---\n\n" if clears and value.get("does_not_rewrite") is True else ""
    )
    body = front + (
        f"# APM ruling — {title}\n\n"
        f"- Consult: `{request['consult_id']}`\n"
        f"- Packet: `{_packet_rel(request['consult_id'], asked_on)}`\n"
        f"- Family: {request['family']}\n"
        f"- Model: {model}\n"
        f"- Ruled on: {_utc_today()}\n\n"
        f"## Question\n\n{request['question']}\n\n"
        f"## Verdict\n\n{value['verdict']}\n\n"
        f"## Rationale\n\n{value['rationale']}\n"
    )
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return rel


def run_worker(request_path: Path) -> int:
    """Run the consultation named by `request_path` and write its answer file; 0 when a verdict landed."""
    from coordinator_core.codex_runner import workflow
    from coordinator_core.ops.dispatch_emit.em_family import family_model
    from coordinator_core.rulings.contract import GATE_ROUTE

    consult_id = request_path.name.removesuffix(".request.json")
    answer = request_path.with_name(f"{consult_id}.json")
    artifact_dir = request_path.with_name(f"{consult_id}.art")
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        family = request["family"]
        model = family_model(family, GATE_ROUTE)
        options = {"agentType": GATE_ROUTE, "schema": VERDICT_SCHEMA, "read_only": True,
                   **_model_options(family, model)}
        value = workflow.run_agent(
            request["prompt"], options,
            repo_root=Path(request["repo_root"]), artifact_dir=artifact_dir,
            backend=family, timeout_s=_CONSULT_TIMEOUT_S, parent_session_id=request["parent_session_id"],
        )
        ruling_ref = _write_ruling(Path(request["repo_root"]), request, model, value)
        _write_answer(answer, {"status": "done", "verdict": value["verdict"], "rationale": value["rationale"],
                               "ruling_ref": ruling_ref})
        return 0
    except Exception as exc:  # noqa: BLE001 -- any failure must reach result() as a failed status
        _write_answer(answer, {"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(run_worker(Path(sys.argv[1])))
