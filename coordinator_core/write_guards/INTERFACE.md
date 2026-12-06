# write_guards — per-guard module interface (READ BEFORE PORTING)

Each ported guard is ONE module `coordinator_core/write_guards/<name>.py` exposing
EXACTLY this interface. The engine (`engine.py`) discovers modules dynamically and runs them.

```python
CLASS = "hard-deny"          # or "advisory". hard-deny can block the tool call; advisory only adds context.
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]   # subset the guard actually acts on
PRIORITY = 50                # int; lower runs first WITHIN its CLASS (assigned per guard in the wave map)

def check(payload: dict) -> dict | None:
    """
    payload: the parsed PreToolUse JSON dict. Keys: tool_name, tool_input(dict),
             session_id, cwd, agent_id (present iff a subagent), agent_type, transcript_path.
             Write/Edit/MultiEdit → tool_input['file_path']; NotebookEdit → tool_input['notebook_path'].
             Write → content; Edit → old_string/new_string; MultiEdit → edits[].
    return:  None to ALLOW/no-op; else the NESTED hookSpecificOutput envelope (see below).
    """
```

## Envelope (return the nested wrapper; flat form silently passes and is WRONG)
hard-deny:
```python
{"hookSpecificOutput": {"hookEventName": "PreToolUse",
    "permissionDecision": "deny", "permissionDecisionReason": "<exact reason string, BYTE-FOR-BYTE>"}}
```
advisory:
```python
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "<exact advisory text>"}}
```

## Fidelity rules (faithful engine-ification, NOT redesign — mirror subagent_sandbox/engine.py's discipline)
1. Do NOT change any deny CONDITION. The blocked set must be identical before/after.
2. New and migrated message sites build an `AlternativeRecord` (`coordinator_core/guard_messages`); `bash_guards/dispatch.py`'s render is the envelope's only author. Byte-for-byte preservation from the `.sh` was a porting rule and applies to unmigrated sites only; a migrated site keeps its legacy EM string byte for byte through `AlternativeRecord.em_text`, a migration bridge whose retirement (EM render from the typed members) is a tracked debt row, not a standing carve-out.
3. Preserve every escape-hatch env var (grep the `.sh` for `COORDINATOR_`/`OVERRIDE`/`ALLOW`) — read `os.environ` exactly as bash read `$VAR`.
4. Preserve side-effects (state-file writes / log appends), wrapped so a failure can NEVER flip the decision (mirror bash `|| true`).
5. Subagent detection: `payload.get("agent_id")` present ⇒ subagent (bare-hex `^[a-f0-9]{12,}$` or named-teammate). Replicate the `.sh`'s exact detection source.
6. Fail direction matches the `.sh`: hard guards fail-CLOSED where bash emits deny on error; advisories/fail-open guards return None on error.
7. Import-safe (no logic at import time). No stdin read (engine passes `payload`). Python 3.11+, stdlib only, plus `yaml` if the guard parses YAML frontmatter (already a agent-klabauter dep; see subagent_sandbox).
8. Reuse shared helpers from `coordinator_core.ops._path_guard` (e.g. `contained_path`) and mirror subagent_sandbox's path-normalization helpers where the guard normalizes paths — don't reinvent.
9. Provenance: top-of-file docstring citing the DoE `.sh` reference path (`coordinator/hooks/scripts/<name>.sh`).

## A hard-deny guard that MUTATES on its allow path must clear the H6 bar

Rule 4 above governs side effects a port INHERITS. A guard that acquires one — any hard-deny
guard that writes, not only a p4 one — is a new design decision and is judged against the bar in
Coordinator-content-repo `coordinator/docs/wiki/perforce-second-class.md` § The floor, in the
checkout-before-edit bullet: the mutation must be idempotent, self-healing, bounded by a runner
timeout, fail-closed, and the guard must be the only seam that sees the write before it lands.

All five, not a majority. The bar lives there because that guard is what forced it to be written;
it governs every future side-effecting guard proposal, and this file is where an engine-side
author will be standing when they need it. `p4_checkout_before_edit.py` is the worked example —
it runs `p4 edit` BEFORE it decides, so a one-shot operator unlock waives the deny and never the
open.

Only write your assigned `<name>.py` module(s). Do NOT edit engine.py, __main__.py, or hooks.json.
