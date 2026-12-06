"""The launcher <-> run-script seam for a multi-ask fan-out.

A launcher script starts each emitted run as a nested workflow child. Nesting is one level deep, so
a child never calls ``workflow()``; the launcher reads for it and passes the texts as start args
(``STAGED_PART_TEXTS_ARG``). The seam is the child's
``stage_pending`` return plus a staged twin: a copy of the run script with ``STAGED_INLINE_SLOT``
replaced by the sha-verified manifest text, at ``staged_twin_rel(run_id, sha256)``. Pure
constants and one pure string function: no I/O, no imports.
"""

# dispatch.emit param the launcher's emit leg sets: renders the script for a launcher to start (no workflow() reader).
LAUNCHER_CHILD_EMIT_PARAM = "launcher_child"

# A launcher child's return when it reaches a stage fold: {handle, ...}.
STAGE_PENDING_KEY = "stage_pending"

# A launcher child's return when its sizing resolved M+: the dispatch.emit params of the {sizing} script the launcher emits and starts once.
CHAIN_HANDOFF_KEY = "chain"

# The one line the twin writer replaces with the verified manifest text.
STAGED_INLINE_SLOT = "const _STAGED_INLINE = null;"

# The inline payload's resume block tells a twin it is past stage and carries what the launcher's own legs settled.
STAGED_RESUME_KEY = "resume"
STAGED_RESUME_FIELDS = ("arm", "sizing_rel", "plan_rel", "tshirt")


# Key the split inline manifest carries naming the on-disk spill (rel path) holding the full manifest.
STAGED_SPILL_KEY = "spill"

# Key a part-carrying twin's inline payload holds: `{manifest key: [{path, sha256, bytes}, ...]}`, the keys that left the
# inline text, each as ordered parts. A part's text is a JSON string literal (a slice of that key's canonical JSON);
# the twin calls no `workflow()`: it takes each part's text from its start args (`STAGED_PART_TEXTS_ARG`), verifies it
# against its handle, concatenates the parsed strings in order and `JSON.parse`s the result into the key. A twin
# started without every part text returns `stage_pending` with `read_deferred` and `reads` (the missing part handles);
# the launcher reads each reader, verifies it, and restarts the twin with the texts.
STAGED_PARTS_KEY = "parts"

# Start-args key holding `{part sha256: verified reader text}` for a part-carrying twin.
STAGED_PART_TEXTS_ARG = "_stage_part_texts"

# Directory of part readers; each is `<sha256 of its part text>.js` (the same content-addressed form as a stage reader). Trap: must equal `reply_sidecar.READER_ROOT`; the launcher rejects a part handle whose path is not under that root.
STAGED_PART_ROOT = "scratch/stage-readers"

# A packed twin carries the manifest text with its repeated JSON strings replaced by `<mark><base36 index><mark>`
# beside `{m: mark, t: [string literals]}` under this key; `STAGED_UNPACK_JS` rebuilds the byte-identical text, so
# the handle stays the full manifest's and every in-script reader sees the whole manifest, with no spill.
STAGED_PACK_KEY = "pack"
STAGED_UNPACK_JS = (
    "function _unpackStaged(o) { const p = o.pack; const a = o.text.split(p.m); "
    "for (let i = 1; i < a.length; i += 2) a[i] = p.t[parseInt(a[i], 36)]; "
    "const r = { ...o }; delete r.pack; r.text = a.join(''); return r; }"
)

# Head of the refusal when a staged twin exceeds the Workflow runner cap (distinct from the relay-corrupt head).
STAGED_TWIN_OVER_CAP_HEAD = "staged twin over the Workflow runner cap"


# invariant: whole-line markers; text between them is read only before stage, and no region holds the STAGED_INLINE_SLOT line.
PLANNING_REGION_OPEN = "// planning-region:open"
PLANNING_REGION_CLOSE = "// planning-region:close"


# Suffix of an emitted run script; the JS readers splice this constant rather than restate it.
RUN_SCRIPT_SUFFIX = ".workflow.mjs"


def twin_run_id(script_rel: str) -> str | None:
    """Run id the staged twin is written under, from the started script path.

    The twin writer reads ``<run_id>.workflow.mjs``, so this stem IS the writer's run id. None when
    the basename lacks the suffix or is a staged twin itself.

    Python reference for the stem rule the generated JS (`fan_launcher._startLoopRun`,
    `ask_compose._chain_stage_loop_js`) restates inline; it has no other production caller.
    """
    base = script_rel.replace("\\", "/").rsplit("/", 1)[-1]
    if not base.endswith(RUN_SCRIPT_SUFFIX):
        return None
    stem = base[: -len(RUN_SCRIPT_SUFFIX)]
    if not stem or ".staged-" in stem:
        return None
    return stem


def staged_twin_rel(run_id: str, sha256: str) -> str:
    """Repo-relative path of the staged twin; callers validate run_id and sha256 (64 lowercase hex)."""
    return f"scratch/warp/{run_id}.staged-{sha256}.workflow.mjs"


def staged_part_rel(sha256: str) -> str:
    """Repo-relative path of the part reader whose part text has ``sha256``; same validation duty as `staged_twin_rel`."""
    return f"{STAGED_PART_ROOT}/{sha256}.js"


def staged_spill_rel(run_id: str, sha256: str) -> str:
    """Repo-relative path of the per-row spill beside the twin; same validation duty as `staged_twin_rel`."""
    return f"scratch/warp/{run_id}.staged-{sha256}.spill.json"
