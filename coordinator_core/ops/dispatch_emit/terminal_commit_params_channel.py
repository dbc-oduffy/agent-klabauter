"""Channel contract for a run's terminal-commit params, shared by emitter and guard.

The commit-stage prompt carries the params as one opaque base64url line (or the legacy
sentinel-fenced block) the agent never copies;
the run-token leg of `block_subagent_commit` reads that block back from the spawn's own
transcript (its computed-task record, which may follow a relayed user-request record) and
writes the params file itself. The agent types only the file path.

Commit hot path: stdlib, `ask_contract.RUN_DIR_ROOT` and the run-token id shape only. No
subprocess, no emit-side import.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import BinaryIO, Optional

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

PARAMS_FILE_NAME = "terminal-commit-params.json"
LAND_PARAMS_FILE_NAME = "land-params.json"
REFUSAL_FILE_NAME = "terminal-commit-params.refused"
BLOCK_OPEN = "-----BEGIN TERMINAL-COMMIT PARAMS-----"
BLOCK_CLOSE = "-----END TERMINAL-COMMIT PARAMS-----"
RELAY_HEADER = "[Workflow harness — user request]"
READ_CAP_BYTES = 64 * 1024
# A spawn prompt embeds the plan row and brief, so a commit-stage record runs past READ_CAP_BYTES.
PROMPT_RECORD_CAP_BYTES = 1024 * 1024
MAX_PROMPT_RECORDS = 8

# Emitted into the composed script; must stay byte-equal to `render_params_block`
# (pinned by the node-gated agreement test). JSON.stringify never emits a raw newline.
PARAMS_BLOCK_JS = (
    "function _terminalCommitParamsBlock(p) {\n"
    f'  return "{BLOCK_OPEN}\\n" + JSON.stringify(p) + "\\n{BLOCK_CLOSE}";\n'
    "}"
)

LINE_PREFIX = "TERMINAL-COMMIT-PARAMS-B64: "

# invariant: byte-equal to `render_params_line` (node-gated agreement test); pure JS because the script runtime is not known to expose Buffer or btoa.
PARAMS_LINE_JS = (
    "function _terminalCommitParamsLine(p){"
    "const b=unescape(encodeURIComponent(JSON.stringify(p))),L=b.length,c=k=>b.charCodeAt(k)|0,"
    'a="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";let o="";'
    "for(let i=0;i<L;i+=3){"
    "const n=c(i)<<16|c(i+1)<<8|c(i+2);"
    'o+=a[n>>18&63]+a[n>>12&63]+(i+1<L?a[n>>6&63]:"")+(i+2<L?a[n&63]:"")}'
    f'return "{LINE_PREFIX}"+o}}'
)

REQUIRED_STR_KEYS = ("run_id", "run_token", "script_path")
_B64URL_BODY = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def params_path(repo_root: object, run_id: object) -> Optional[Path]:
    """Canonical params file for a run, or None when `run_id` is not a valid run id."""
    if not isinstance(run_id, str) or not run_token._RUN_ID_RE.match(run_id):
        return None
    return Path(str(repo_root)) / RUN_DIR_ROOT / run_id / PARAMS_FILE_NAME


def land_params_path(repo_root: object, run_id: object) -> Optional[Path]:
    """Sibling of `params_path` holding the run's product params; None for an invalid run id."""
    path = params_path(repo_root, run_id)
    return None if path is None else path.with_name(LAND_PARAMS_FILE_NAME)


def _canonical_run_id(path: str) -> Optional[str]:
    """The run id when `path` has the canonical `<RUN_DIR_ROOT>/<run_id>/<PARAMS_FILE_NAME>` tail."""
    parts = PurePath(path).parts
    root = PurePath(RUN_DIR_ROOT).parts
    if len(parts) < len(root) + 2 or parts[-1] != PARAMS_FILE_NAME:
        return None
    if parts[-2 - len(root) : -2] != root:
        return None
    run_id = parts[-2]
    return run_id if run_token._RUN_ID_RE.match(run_id) else None


def canonical_run_id(path: object) -> Optional[str]:
    """The run id of a canonical params path, else None (including a non-string `path`)."""
    return _canonical_run_id(path) if isinstance(path, str) else None


def repo_root_of(path: str, cwd: object = None) -> Optional[Path]:
    """The repo root a canonical params path sits under (the typed path resolved against `cwd`
    with its canonical tail stripped), or None for a non-canonical path. Pure path arithmetic."""
    if canonical_run_id(path) is None:
        return None
    typed = Path(path) if cwd is None else Path(cwd, path)
    return typed.parents[len(PurePath(RUN_DIR_ROOT).parts) + 1]


def note_refusal(params_path: str, leg: str) -> None:
    """Record the guard's refusal leg beside a canonical params path; best effort, never raises.

    The hook's refusal text is dropped when the deny is demoted to allow, so the op's
    "never written" error would otherwise name no cause.
    """
    if _canonical_run_id(params_path) is None:
        return
    try:
        Path(params_path).with_name(REFUSAL_FILE_NAME).write_text(leg, encoding="utf-8", newline="\n")
    except OSError:
        pass


def clear_refusal(params_path: str) -> None:
    """Remove the refusal note beside a canonical params path; best effort, never raises."""
    if _canonical_run_id(params_path) is None:
        return
    try:
        Path(params_path).with_name(REFUSAL_FILE_NAME).unlink(missing_ok=True)
    except OSError:
        pass


def is_canonical_params_path(path: str) -> bool:
    """True when `path` has the canonical `<RUN_DIR_ROOT>/<run_id>/<PARAMS_FILE_NAME>` tail."""
    return _canonical_run_id(path) is not None


_MAX_ROOT_WALK = 16


def find_existing(path: str, cwd: object = None) -> Optional[Path]:
    """The canonical params file `path` names, resolved against `cwd` and then its ancestors.

    A relative typed path misses when the caller's cwd is below the repo root; the run's
    canonical tail then resolves against an ancestor. Stats only, no git spawn. None for a
    non-canonical path or when no candidate is a file.
    """
    run_id = _canonical_run_id(path)
    if run_id is None:
        return None
    typed = Path(path) if cwd is None else Path(cwd, path)
    if typed.is_file():
        return typed
    if cwd is None or Path(path).is_absolute():
        return None
    tail = Path(RUN_DIR_ROOT) / run_id / PARAMS_FILE_NAME
    base = Path(cwd)
    for root in [base, *list(base.parents)[:_MAX_ROOT_WALK]]:
        if (root / tail).is_file():
            return root / tail
    return None


def _fail_open_ts(line: str) -> Optional[float]:
    for field in line.split():
        if field.startswith("ts="):
            try:
                stamp = datetime.strptime(field[3:], "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return None
            return stamp.replace(tzinfo=timezone.utc).timestamp()
    return None


def door_fail_open_note(repo_root: object, run_id: object) -> Optional[str]:
    """`<ts> cause=<...>` of the newest door fail-open logged at or after the run token's mint, or None.

    Reads the last `READ_CAP_BYTES` of `<settings home>/state/door-fail-open.log`; the lines carry
    no run id, so the match is by time only. None with no live token record, no settings home,
    an unreadable log or no such line. Never raises; spawns nothing.
    """
    try:
        minted = run_token.minted_at(Path(str(repo_root)), str(run_id))
        if minted is None:
            return None
        from coordinator_core._settings_home import settings_home

        with open(settings_home() / "state" / "door-fail-open.log", "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - READ_CAP_BYTES))
            tail = fh.read(READ_CAP_BYTES).decode("utf-8", errors="replace")
    except Exception:
        return None
    for line in reversed(tail.splitlines()):
        ts = _fail_open_ts(line)
        if ts is not None and ts + 1 >= minted:  # log stamps truncate to whole seconds
            stamp = next(f for f in line.split() if f.startswith("ts="))[3:]
            cause = line.partition("cause=")[2].strip()
            return f"{stamp} cause={cause}"
    return None


_SPAWN_TRANSCRIPT_CAP = 16


def _spawn_prompt_for_run(repo_root: object, run_id: str) -> Optional[str]:
    """The spawn prompt whose params block is `run_id`'s, else None. Never raises.

    Reads the run's emitting session (its emission receipt) and that one session's newest
    `subagents/workflows/*/agent-*.jsonl` transcripts, capped at `_SPAWN_TRANSCRIPT_CAP`. The
    session comes from the receipt, never from the process environment: a warm-served retry
    runs in the engine, whose environment is not the caller's.
    """
    try:
        from coordinator_core.ops.dispatch_emit.halted_run import recorded_emitter

        session = recorded_emitter(Path(str(repo_root)), run_id)
        if not session or "/" in session or "\\" in session or session in (".", ".."):
            return None
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
        found = []
        for transcript in home.glob(f"projects/*/{session}/subagents/workflows/*/agent-*.jsonl"):
            try:
                found.append((transcript.stat().st_mtime, transcript))
            except OSError:
                continue
        found.sort(key=lambda item: item[0], reverse=True)
        for _, transcript in found[:_SPAWN_TRANSCRIPT_CAP]:
            prompt = read_spawn_prompt(str(transcript))
            params = prompt_params(prompt)
            if params is not None and params["run_id"] == run_id:
                return prompt
    except Exception:
        return None
    return None


def recover_params(repo_root: object, run_id: object) -> Optional[Path]:
    """Re-materialize the run's params file; the path, else None.

    Source order: the recorded product params (`land-params.json`), then the run's own spawn
    prompt through `materialize_from_prompt`, the guard writer's leg, so token admission is the
    same one. The prompt route covers a PreToolUse door that failed open and never ran that writer.
    """
    target = params_path(repo_root, run_id)
    if target is None:
        return None
    recorded = recorded_land_params(repo_root, run_id)
    if recorded is not None:
        return target if materialize(target, recorded) else None
    prompt = _spawn_prompt_for_run(repo_root, str(run_id))
    if prompt is None:
        return None
    written, leg = materialize_from_prompt(repo_root, prompt)
    return written if leg is None else None


def missing_file_diagnosis(path: str, cwd: object = None) -> Optional[str]:
    """Message naming the params file's writer when `path` is a run's canonical params path.

    One path parse, one existence check (`find_existing`; None when the file is there, so the
    message never claims absence of a present file) and one best-effort read of the refusal
    note `note_refusal` left beside it, then of the door fail-open log when no note exists.
    None for any other path.
    """
    run_id = _canonical_run_id(path)
    if run_id is None:
        return None
    if find_existing(path, cwd) is not None:
        return None
    try:
        leg = Path(path).with_name(REFUSAL_FILE_NAME).read_text(encoding="utf-8").strip()[:200]
    except OSError:
        leg = ""
    fail_open = None if leg else door_fail_open_note(repo_root_of(path, cwd), run_id)
    cause = (
        f"The guard last refused this run's params with {leg}."
        if leg
        else (
            f"The PreToolUse door failed open ({fail_open}) after this run's token was minted, so "
            "`block_subagent_commit`'s run-token writer leg was likely skipped (the log carries no run id)."
        )
        if fail_open
        else (
            "No refusal note exists, so `block_subagent_commit`'s run-token writer was not "
            "reached on this Bash call: that leg did not run or refused this command. "
            "On a hookless backend the headless runner writes it before the git-commit-agent "
            "spawns, and that write did not run either."
        )
    )
    return (
        f"terminal_commit params file for run {run_id} was never written. Its writer is the "
        "commit stage's `block_subagent_commit` run-token leg, which writes it from the spawn "
        "prompt's params block on the git-commit-agent's Bash call, or the headless runner "
        f"before a git-commit-agent child spawns. {cause} "
        "Not dispatched; nothing committed."
    )


def render_params_block(params: dict) -> str:
    body = json.dumps(params, separators=(",", ":"), ensure_ascii=False)
    return f"{BLOCK_OPEN}\n{body}\n{BLOCK_CLOSE}"


def render_params_line(params: dict) -> str:
    """The one-line opaque carrier: `LINE_PREFIX` plus unpadded base64url of the compact UTF-8 JSON."""
    body = json.dumps(params, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return LINE_PREFIX + base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode_params_line(line: str) -> Optional[dict]:
    payload = line[len(LINE_PREFIX) :].strip()
    if not payload or not _B64URL_BODY.issuperset(payload) or len(payload) % 4 == 1:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8"))
    except ValueError:
        return None


def prompt_params(prompt: object) -> Optional[dict]:
    """The params dict from the prompt's single carrier, or None on anything else.

    The carrier is either one `LINE_PREFIX` line or the legacy open/JSON/close block; exactly one
    of the two, so a prompt holding both (or two lines) is None.

    Lines are stripped because the harness indents computed task text. Split on `\n` only:
    `str.splitlines` also breaks on U+2028/U+2029/U+0085, which `JSON.stringify` leaves raw
    inside a string value, so a params note holding one would orphan the block.
    """
    if not isinstance(prompt, str):
        return None
    lines = [ln.strip() for ln in prompt.split("\n")]
    carrier_lines = [ln for ln in lines if ln.startswith(LINE_PREFIX)]
    if carrier_lines:
        if len(carrier_lines) != 1 or BLOCK_OPEN in lines or BLOCK_CLOSE in lines:
            return None
        params = _decode_params_line(carrier_lines[0])
    else:
        if lines.count(BLOCK_OPEN) != 1 or lines.count(BLOCK_CLOSE) != 1:
            return None
        start = lines.index(BLOCK_OPEN)
        if lines.index(BLOCK_CLOSE) != start + 2:
            return None
        try:
            params = json.loads(lines[start + 1])
        except ValueError:
            return None
    if not isinstance(params, dict):
        return None
    if not all(isinstance(params.get(k), str) for k in REQUIRED_STR_KEYS):
        return None
    return params


def _is_workflow_spawn_path(transcript_path: str) -> bool:
    parts = transcript_path.replace("\\", "/").split("/")
    return any(a == "subagents" and b == "workflows" for a, b in zip(parts, parts[1:]))


def spawn_transcript_path(payload: dict) -> Optional[str]:
    """The workflow spawn's own transcript for a subagent hook payload, or None.

    A subagent's PreToolUse payload hands over the parent session's transcript, whose
    sibling `<session>/subagents/workflows/<wf>/agent-<agent_id>.jsonl` is the spawn's own;
    `agent_transcript_path` and a transcript already under `subagents/workflows/` are taken as is.
    One bounded glob of that directory, keyed on the harness-supplied agent id.
    """
    for key in ("agent_transcript_path", "transcript_path"):
        value = payload.get(key)
        if isinstance(value, str) and _is_workflow_spawn_path(value):
            return value
    session = payload.get("transcript_path")
    agent_id = payload.get("agent_id")
    if not (isinstance(session, str) and session.endswith(".jsonl")):
        return None
    if not (isinstance(agent_id, str) and agent_id.isalnum()):
        return None
    try:
        hits = sorted(Path(session[: -len(".jsonl")]).glob(f"subagents/workflows/*/agent-{agent_id}.jsonl"))
    except OSError:
        return None
    return str(hits[0]) if len(hits) == 1 else None


def _read_record_content(fh: BinaryIO) -> tuple[bool, Optional[str]]:
    """(more, content) for the next transcript line; content is its `type: user` string, else None.

    An over-cap line is drained unparsed and yields None content. `more` is False at EOF.
    """
    line = fh.readline(PROMPT_RECORD_CAP_BYTES + 1)
    if not line:
        return False, None
    if len(line) > PROMPT_RECORD_CAP_BYTES:
        while not line.endswith(b"\n"):
            line = fh.readline(PROMPT_RECORD_CAP_BYTES)
            if not line:
                return False, None
        return True, None
    record = json.loads(line.decode("utf-8"))
    if not isinstance(record, dict) or record.get("type") != "user":
        return True, None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return True, content if isinstance(content, str) else None


def read_spawn_prompt(transcript_path: object) -> Optional[str]:
    """`read_prompt_record` restricted to a workflow spawn's own transcript. Never raises."""
    if not isinstance(transcript_path, str) or not _is_workflow_spawn_path(transcript_path):
        return None
    return read_prompt_record(transcript_path)


def read_prompt_record(transcript_path: str) -> Optional[str]:
    """The dispatch prompt record of any subagent transcript, or None. Never raises.

    The first `type: user` string record that is not the harness's relayed user request,
    within the first `MAX_PROMPT_RECORDS` lines: the harness can place `attachment` records
    (instruction files, hook context) ahead of it. The relay record's content is discarded
    unsearched because relayed user text can quote a block. Over-cap lines are skipped unparsed.
    Grants nothing about who wrote the transcript; a params-block reader takes `read_spawn_prompt`.
    """
    try:
        with open(transcript_path, "rb") as fh:
            for _ in range(MAX_PROMPT_RECORDS):
                more, content = _read_record_content(fh)
                if not more:
                    return None
                if content is not None and not content.startswith(RELAY_HEADER):
                    return content
            return None
    except (OSError, ValueError):
        return None


def _write_atomic(path: Path, data: bytes) -> bool:
    tmp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tcp-", suffix=".tmp")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
        return True
    except OSError:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False


def materialize(path: Path, params: dict) -> bool:
    """Write `params` as ASCII-only JSON via temp file plus `os.replace`; False on failure.

    A product write (no `halted_by`, an `inline_review` dict) also records the same bytes at the
    `land-params.json` sibling; a failed sibling write never changes the return.
    """
    try:
        data = json.dumps(params, ensure_ascii=True).encode("ascii")
    except (ValueError, TypeError):
        return False
    if not _write_atomic(path, data):
        return False
    if "halted_by" not in params and isinstance(params.get("inline_review"), dict):
        _write_atomic(path.with_name(LAND_PARAMS_FILE_NAME), data)
    return True


def token_admitted(repo_root: object, run_id: object, token: object, script_path: object) -> bool:
    """True when `token` is one this run minted for `script_path`: a halted or retired own token, a spent receipt,
    or a refire's token under the launcher script the run's newest refire started.

    The one predicate the params writer (`materialize_from_prompt`) and the commit guard's existing-file read
    (`block_subagent_commit._prompt_sourced_params_admit_leg`) share, so neither can admit what the other refuses.
    Read-only; another run's token, a forged one or any other script never match.
    """
    root = str(repo_root)
    return bool(
        run_token.halt_own_token(root, run_id, token, script_path)
        or run_token.spent_receipt(root, run_id, token, script_path) is not None
        or run_token.refire_own_token(root, run_id, token, script_path)
    )


def rebound_params(repo_root: object, params: dict) -> Optional[dict]:
    """`params` with `script_path` rebound to the run's newest launcher script, or None.

    Unchanged (same object) when `token_admitted` for its own script. Otherwise, when the run's newest
    launcher (`halt_resume_record.latest_launcher`) names a different script S, `params`' own script is one of
    the run's two engine spellings (`run_token._engine_spellings`) and the token is bound to S
    (`run_token.admits` for a live `bind_resume_token` token, or `token_admitted`), a copy with
    `script_path` = S. None for a token not bound to the launcher script, no launcher, or an unreadable record.
    """
    rid, tok, script = params["run_id"], params["run_token"], params["script_path"]
    if token_admitted(repo_root, rid, tok, script):
        return params
    try:
        from coordinator_core.ops.dispatch_emit import halt_resume_record
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        launcher = halt_resume_record.latest_launcher(record_dir(Path(str(repo_root)), str(rid)))
    except (OSError, ValueError):
        return None
    if launcher is None:
        return None
    target = launcher["script_path"]
    root = Path(str(repo_root))
    if target == script or run_token._same_script(root, target, script):
        return None
    if run_token._canonical_script(root, script) not in run_token._engine_spellings(root, rid):
        return None
    if run_token.admits(Path(str(repo_root)), rid, tok, target) or token_admitted(repo_root, rid, tok, target):
        return {**params, "script_path": target}
    return None


def materialize_from_prompt(repo_root: object, prompt: object) -> tuple[Optional[Path], Optional[str]]:
    """Write the run's params file from `prompt`'s params block; (written_path, None) or (canonical_or_None, leg).

    Trap: params come only from the prompt's single block, never from agent-typed text and never
    from a file at a typed path (reading one would let any file authorize a commit). The run
    token is checked read-only. Refusal legs: `no-params-block`, `params-path`, `params-token`,
    `params-write`. Never raises.
    """
    params = prompt_params(prompt)
    if params is None:
        return None, "no-params-block"
    canonical = params_path(repo_root, params["run_id"])
    if canonical is None:
        return None, "params-path"
    params = rebound_params(repo_root, params)
    if params is None:
        return canonical, "params-token"
    if not materialize(canonical, params):
        return canonical, "params-write"
    return canonical, None


def prewrite_for_spawn(repo_root: object, prompt: object) -> tuple[Optional[Path], Optional[str]]:
    """Pre-spawn write of the run's params file from the spawn `prompt`: (path, None) or (canonical_or_None, leg).

    `materialize_from_prompt` plus removal of a stale refusal note on success, so a retried spawn
    does not leave a note contradicting the file now on disk. Same refusal legs and trap as
    `materialize_from_prompt`. Never raises.
    """
    path, leg = materialize_from_prompt(repo_root, prompt)
    if path is not None and leg is None:
        clear_refusal(str(path))
    return path, leg


# The SubagentStart leg that calls `prewrite_for_spawn` before a commit agent's first tool call.
PRE_SPAWN_WRITER_FILE = Path(__file__).resolve().parents[2] / "hooks" / "cater_subagent_start.py"
PRE_SPAWN_WRITER_CALL = "chan.prewrite_for_spawn("


def params_writer_bound(repo_root: object, run_id: object) -> bool:
    """True when `run_id` is a valid run id and the pre-spawn writer seam calls `prewrite_for_spawn`.

    A composer refuses a commit brief naming a params path for which this is False: nothing
    would write that file before the agent runs. File read only, no import of the hook module.
    """
    if params_path(repo_root, run_id) is None:
        return False
    try:
        return PRE_SPAWN_WRITER_CALL in PRE_SPAWN_WRITER_FILE.read_text(encoding="utf-8")
    except OSError:
        return False


def recorded_land_params(repo_root: object, run_id: object) -> Optional[dict]:
    """The product params recorded for `run_id`, or None. Never raises.

    Trap: a halt's params block lands on the same canonical params path and erased the product
    params of a run cut by an engine stop; this sibling is written only by a product write, so a
    halt leaves it. None unless its run_id matches, the required string keys are strings and
    `inline_review` is a dict.
    """
    path = land_params_path(repo_root, run_id)
    if path is None:
        return None
    try:
        params = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(params, dict) or params.get("run_id") != run_id:
        return None
    if not all(isinstance(params.get(k), str) for k in REQUIRED_STR_KEYS):
        return None
    if not isinstance(params.get("inline_review"), dict):
        return None
    return params
