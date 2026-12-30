"""Stage the large static runs of a composed ask prompt as record-dir files the agent reads by path.

`stage` records one body into the caller's sink and returns the JS literal that stands in for it;
`stage_literal_runs` finds the bodies inside a prompt expression. The composed script holds the
pointer, the engine writes the sink to `<record_dir>/prompts/<name>.md` (op.py), and the agent
receives the same text through Read. Composition stays pure: nothing here touches disk.

Trap: a run is staged only when every escape in it is one this module decodes; any other escape
leaves the run inline rather than guessing its text.

Compose authority: `publish_bodies` is the one writer of staged bodies (emit in op.py, compose_only and
resume recompose in halt_resume_build.py) and `verify` the one reader gate (ask_gate, ask_stage); both
serialise under one per-prompts-dir lock. Recovery: a run refused for a changed body recovers by the
halt-resume recompose, which republishes the review bodies as a newly attested body and manifest.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import re
from bisect import bisect_right
from collections.abc import Iterator
from pathlib import Path
from typing import Callable

from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME as LAND_RUN_OP
from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_INLINE_SLOT
from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan, _scan_literals, string_end
from coordinator_core.ops.workflow_fire.worker_preamble import bind_engine_commands, needs_binding
from coordinator_core.ops.workflow_scaffold import _js_string_literal

#: Directory under the record dir that holds staged prompt bodies.
PROMPTS_DIR = "prompts"
#: The backend a staged body is bound for: a worker with no Bash tool, so "native shell" is PowerShell on nt.
STAGED_BACKEND = "codex"
#: Smallest decoded run (UTF-8 bytes) staged by path: every static body at or above it leaves the script.
MIN_STAGE_BYTES = 200

_ESCAPES = {"\\": "\\", "'": "'", '"': '"', "n": "\n", "t": "\t", "r": "\r"}
_ESC = re.compile(r"\\(.)", re.S)
_JOIN = " + "

Stager = Callable[[str, str], str]
_PROMPT_TAIL = ".md in full and follow it as the rest of this brief.\n"


def stage(name: str, text: str, sink: dict[str, str], *, record_dir: str) -> str:
    """Record ``text`` as ``name`` in ``sink`` and return the JS literal pointing at its record-dir file.

    A text in `_result_texts()` is returned as its own inline literal and records nothing.

    ``record_dir`` is the pointer's path prefix and must be absolute, so a leg whose cwd is not the
    repo holding the record dir (a cross-repo ask) still resolves it. A name already recorded with
    other text is refused.

    The body is bound to the engine interpreter here, the one point every staged leg prompt passes: a
    committed composer keeps the portable `python -m coordinator_core...` form, but the agent reading
    the file may not have that `python` or an importable `coordinator_core`.
    """
    if text in _result_texts():
        return _js_string_literal(text)
    _record_prompt(name, bind_settings_home(bind_engine_commands(text, backend=STAGED_BACKEND)), sink)
    return _js_string_literal(f"Read {record_dir}/{PROMPTS_DIR}/{name}{_PROMPT_TAIL}")


@functools.lru_cache(maxsize=1)
def _result_texts() -> frozenset[str]:
    """The literal strings of the emitted demotion code: they go into the halt record and no agent reads them, so no stager moves them."""
    from coordinator_core.ops.dispatch_emit.acceptance_gate import DEMOTE_RED_JS

    runs = _literal_runs(DEMOTE_RED_JS)
    decoded = ([_decode(DEMOTE_RED_JS[s + 1 : e - 1]) for s, e in run] for run in runs)
    joined = ("".join(texts) for texts in decoded if all(t is not None for t in texts))
    return frozenset(text for text in joined if is_prompt_prose(text))


def _record_prompt(name: str, text: str, sink: dict[str, str]) -> None:
    if sink.get(name, text) != text:
        raise ValueError(f"staged prompt {name!r} already recorded with different text")
    sink[name] = text


#: File under `<record_dir>/prompts/` holding the flat `{name: sha256}` map of every staged body (name without `.md`).
MANIFEST_FILE = "manifest.json"


class StagedBodyRefused(Exception):
    """A staged body failed its hash check: ``name`` is the body, ``kind`` is `missing` or `changed`."""

    def __init__(self, name: str, kind: str) -> None:
        super().__init__(f"StagedBodyRefused: staged body {name!r} is {kind}")
        self.name = name
        self.kind = kind


def body_sha256(text: str) -> str:
    """The sha256 hex of ``text`` as written to a staged file (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: A sink key naming a phase child: `<record_dir>/phases/<name>.phase-<sha256>.workflow.mjs` (`ask_phase_children.child_rel`).
_CHILD_KEY = re.compile(r"(?:[A-Za-z0-9._-]+/)+phases/([a-z0-9][a-z0-9-]*\.phase-([0-9a-f]{64})\.workflow\.mjs)")
#: The manifest name of a phase child: its path under the record dir.
_CHILD_NAME = re.compile(r"phases/[a-z0-9][a-z0-9-]*\.phase-[0-9a-f]{64}\.workflow\.mjs")


def is_child_key(key: str) -> bool:
    """Whether the sink key ``key`` names a phase child rather than a staged prompt."""
    return _CHILD_KEY.fullmatch(key) is not None


def manifest_name(key: str) -> str:
    """The manifest name of the sink key ``key``: `phases/<file>` for a phase child, ``key`` for a staged prompt."""
    child = _CHILD_KEY.fullmatch(key)
    return f"phases/{child.group(1)}" if child else key


def body_path(prompts, name: str) -> "Path":
    """The file holding the manifest entry ``name``: `<record_dir>/phases/<file>` for a phase child, `<prompts>/<name>.md` otherwise."""
    if _CHILD_NAME.fullmatch(name):
        return Path(prompts).parent / name
    return Path(prompts) / f"{name}.md"


def manifest_of(sink: dict[str, str]) -> dict[str, str]:
    """The manifest name -> sha256 map of every body in ``sink`` (a phase child under its `phases/<file>` name)."""
    return {manifest_name(name): body_sha256(text) for name, text in sink.items()}


def write_manifest(prompts_dir, manifest: dict[str, str]) -> None:
    """Write ``manifest`` as `MANIFEST_FILE` in ``prompts_dir`` (created if absent), sorted, LF newlines."""
    import json
    from pathlib import Path

    from coordinator_core.atomic_replace import atomic_write_bytes

    target = Path(prompts_dir)
    target.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target / MANIFEST_FILE, json.dumps(manifest, sort_keys=True).encode("utf-8"))


def publish_bodies(prompts_dir, bodies: dict[str, str], write=None) -> dict[str, str]:
    """Write every body in ``bodies`` as `<prompts_dir>/<name>.md`, then atomically replace `MANIFEST_FILE` with
    the merged map; returns it. The one writer of staged bodies: no caller writes a `.md` there directly.

    ``write(path, data: bytes)`` writes one body (default `atomic_write_bytes`). Bodies land before the manifest,
    so a reader sees the old (bodies, manifest) or the new. The merge keeps a prior entry only for a name not in
    ``bodies`` whose file still hashes to it, so no entry outlives a rewritten or vanished body; an unreadable
    prior manifest is dropped, not trusted. A write that raises before the manifest lands restores every body it
    already replaced (best effort) and re-raises, so a failed publish never leaves new bodies under the old manifest.
    """
    from pathlib import Path

    from coordinator_core.atomic_replace import atomic_write_bytes

    put = write or atomic_write_bytes
    target = Path(prompts_dir)
    if target.is_symlink() or (target / MANIFEST_FILE).is_symlink():
        raise StagedBodyRefused(MANIFEST_FILE, "changed")
    target.mkdir(parents=True, exist_ok=True)
    for key, text in bodies.items():
        child = _CHILD_KEY.fullmatch(key)
        if child and child.group(2) != body_sha256(text):
            raise ValueError(f"phase child {key!r} does not hash to the sha256 its name carries")
    written = manifest_of(bodies)
    validate_inventory(written)
    with _publish_lock(target):
        undo: list[tuple[Path, bytes | None]] = []
        try:
            for name, text in bodies.items():
                path = _safe_body_path(target, manifest_name(name))
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    undo.append((path, path.read_bytes()))
                except OSError:
                    undo.append((path, None))
                put(path, text.encode("utf-8"))
            try:
                prior = _read_manifest(target) or {}
            except StagedBodyRefused:
                prior = {}
            merged: dict[str, str] = {}
            published = {name.casefold() for name in written}
            for name, sha in prior.items():
                if name.casefold() in published:
                    continue
                try:
                    if hashlib.sha256(_safe_body_path(target, name).read_bytes()).hexdigest() == sha:
                        merged[name] = sha
                except (OSError, StagedBodyRefused):
                    continue
            merged.update(written)
            validate_inventory(merged)
            write_manifest(target, merged)
        except BaseException:
            for path, old in reversed(undo):
                try:
                    if old is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write_bytes(path, old)
                except OSError:
                    pass
            raise
    return merged


#: Seconds `publish_bodies` and `verify` wait for the per-prompts-dir lock (DR-344 brightline: at most 0.5).
PUBLISH_LOCK_TIMEOUT_S = 0.5


def _publish_lock(prompts) -> "contextlib.AbstractContextManager[None]":
    """Exclusive per-prompts-dir lock (`held_lock` on `<prompts>/manifest.json`, default per-machine namespace).

    Non-reentrant: never call `publish_bodies` or `verify` while holding it. Raises `LockTimeout` on contention."""
    from pathlib import Path

    from coordinator_core.locked_write import held_lock

    return held_lock(
        Path(prompts) / MANIFEST_FILE, timeout=PUBLISH_LOCK_TIMEOUT_S, holder_label="ask_staged_prompts"
    )


#: Seconds `verify` waits before its one re-read of a manifest a body mismatched, so an engine republish in flight lands.
SETTLE_S = 0.25


def _settle() -> None:
    import time

    time.sleep(SETTLE_S)


def _read_manifest(prompts) -> dict[str, str] | None:
    """The parsed ``prompts/manifest.json``; None when absent; refuses as `MANIFEST_FILE` when unreadable or malformed."""
    import json

    manifest_path = prompts / MANIFEST_FILE
    if prompts.is_symlink() or manifest_path.is_symlink():
        raise StagedBodyRefused(MANIFEST_FILE, "changed")
    try:
        raw = manifest_path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise StagedBodyRefused(MANIFEST_FILE, "changed") from None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise StagedBodyRefused(MANIFEST_FILE, "changed") from None
    validate_inventory(manifest)
    if not manifest and any(prompts.glob("*.md")):
        raise StagedBodyRefused(MANIFEST_FILE, "changed")
    return manifest


#: `ask_compose._unique_stager` files a second text under a name already taken as `<name>~2`, `<name>~3`, ...
_PROMPT_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:~[0-9]+)?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)


def validate_inventory(inventory) -> None:
    """Reject malformed names and digests before resolving any manifest entry as a path."""
    if not isinstance(inventory, dict):
        raise StagedBodyRefused(MANIFEST_FILE, "changed")
    seen = set()
    for name, digest in inventory.items():
        if not isinstance(name, str) or not (
            _CHILD_NAME.fullmatch(name)
            or (_PROMPT_NAME.fullmatch(name) and not _RESERVED.fullmatch(name.split(".", 1)[0]))
        ):
            raise StagedBodyRefused(MANIFEST_FILE, "changed")
        folded = name.casefold()
        if folded in seen or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise StagedBodyRefused(MANIFEST_FILE, "changed")
        seen.add(folded)


def _safe_body_path(prompts, name: str) -> Path:
    path = body_path(prompts, name)
    if path.parent.is_symlink() or path.is_symlink():
        raise StagedBodyRefused(name, "changed")
    return path


def _check_bodies(prompts, manifest: dict[str, str]) -> None:
    for name in sorted(manifest):
        try:
            data = _safe_body_path(prompts, name).read_bytes()
        except OSError:
            raise StagedBodyRefused(name, "missing") from None
        if hashlib.sha256(data).hexdigest() != manifest[name]:
            raise StagedBodyRefused(name, "changed")


def _verify_inventory(prompts, expected, *, previous=None) -> None:
    manifest = _read_manifest(prompts)
    if manifest is None:
        if previous is not None:
            raise previous
        if expected:
            raise StagedBodyRefused(MANIFEST_FILE, "missing")
        return
    for name, digest in expected.items():
        if manifest.get(name) != digest:
            kind = "changed" if name in manifest else "missing"
            raise StagedBodyRefused(name, kind)
    _check_bodies(prompts, manifest)


def verify(record_dir, expected=None) -> None:
    """Check every body named in ``<record_dir>/prompts/manifest.json`` exists and hashes to its entry.

    Raises `StagedBodyRefused` naming the first body (sorted) that is `missing` or `changed`. Fail-closed: a
    manifest that is unreadable, not a flat name -> sha map, or empty beside staged `.md` bodies is refused as
    name `MANIFEST_FILE`, kind `changed`. No manifest at all is not checked (the emit route writes none).
    A recorded `expected` inventory requires its manifest entries and their exact digests. The check reads
    only manifest entries and their bodies.

    The manifest read and hash pass run under the same per-prompts-dir lock `publish_bodies` holds across its
    bodies and manifest, so a reader only sees a finished (bodies, manifest) pair; a mismatch under the lock is
    a real tamper and is raised at once, with no settle wait. Only when the lock cannot be had within
    `PUBLISH_LOCK_TIMEOUT_S` (`LockTimeout`) does verify fall back to the settle path: a refusal is confirmed
    once, after `SETTLE_S` the manifest is re-read and every body checked afresh against it, so an engine
    republish in flight between the reads passes; a mismatch that survives the re-read is raised.
    The manifest is published by one atomic replace (`write_manifest`), so a re-read never sees half of one.
    """
    from pathlib import Path

    from coordinator_core.locked_write import LockTimeout

    prompts = Path(record_dir) / PROMPTS_DIR
    expected = {} if expected is None else expected
    validate_inventory(expected)
    try:
        with _publish_lock(prompts):
            _verify_inventory(prompts, expected)
            return
    except LockTimeout:
        pass
    _verify_settled(prompts, expected)


def _verify_settled(prompts, expected=None) -> None:
    """Confirm one refusal after a concurrent publisher may have settled."""
    expected = {} if expected is None else expected
    try:
        _verify_inventory(prompts, expected)
        return
    except StagedBodyRefused as first:
        refusal = first
    _settle()
    _verify_inventory(prompts, expected, previous=refusal)


def main(argv: list[str]) -> int:
    """`verify <record_dir>`: exit 0 when every staged body verifies, 1 printing the refusal, 2 on bad usage."""
    import sys

    if len(argv) != 2 or argv[0] != "verify":
        print("usage: python -m coordinator_core.ops.dispatch_emit.ask_staged_prompts verify <record_dir>", file=sys.stderr)
        return 2
    try:
        verify(argv[1])
    except StagedBodyRefused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("verify: ok")
    return 0


#: Hash digits a staged body's file name starts with, tried in order; a longer one is used only when a shorter name in the sink holds other text.
STAGED_NAME_DIGITS = (8, 12, 16, 64)


def _body_name(body: str, sink: dict[str, str]) -> str:
    """`p-<hash digits>` for ``body``: the shortest of `STAGED_NAME_DIGITS` that ``sink`` does not already hold with other text."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    for width in STAGED_NAME_DIGITS:
        name = f"p-{digest[:width]}"
        if sink.get(name, body) == body:
            return name
    return f"p-{digest}"


def compact_staging(sink: dict[str, str], record_dir: str) -> tuple[Stager, str]:
    """Share one path builder and one file per delivered body, including pointers inside templates."""
    fn = "_readStagedPrompt"
    names: dict[str, tuple[str, str]] = {}

    def staged(_name: str, text: str) -> str:
        if text.endswith(f"/{PROMPTS_DIR}/") or text == _PROMPT_TAIL:
            return _js_string_literal(text)  # the reader's own pieces: staging them makes it call itself
        if text in _result_texts():
            return _js_string_literal(text)
        known = names.get(text)
        if known is None:
            body = bind_settings_home(bind_engine_commands(text, backend=STAGED_BACKEND))
            name = _body_name(body, sink)
            names[text] = (name, body)
        else:
            name, body = known
        _record_prompt(name, body, sink)  # invariant: a pass that restored the sink leaves the cached name unrecorded
        return f"{fn}({_js_string_literal(name)})"

    prefix = _js_string_literal(f"Read {record_dir}/{PROMPTS_DIR}/")
    tail = _js_string_literal(_PROMPT_TAIL)
    return staged, f"const {fn} = (n) => {prefix} + n + {tail};"


@functools.lru_cache(maxsize=4096)
def _decode(content: str) -> str | None:
    """The text a single-quoted literal's escaped ``content`` denotes, or None on an escape not decoded."""
    if "\\" not in content:
        return content
    for m in _ESC.finditer(content):
        if m.group(1) not in _ESCAPES:
            return None
    return _ESC.sub(lambda m: _ESCAPES[m.group(1)], content)


_SENTENCE_BOUNDARY = ". "
_LONG_LINE = 240


def _code_span_edges(js: str, run: list[tuple[int, int]], text: str) -> tuple[int, int]:
    """The ``[lead, tail)`` slice of ``text`` safe to stage without cutting a dynamic instruction's line or code
    span: an odd backtick count opens or closes a code span around a neighbouring JS operand, and a balanced run
    ending mid-line or wrapping dynamic CLI tokens (`[`, `]`, `--`) before/after an operand keeps that boundary
    line inline so the staged file never splits a command or sentence across the operand."""
    lead, tail = 0, len(text)
    odd_ticks = text.count("`") % 2
    if js[max(0, run[0][0] - len(_JOIN)) : run[0][0]] == _JOIN:
        first_line = text.split("\n", 1)[0]
        if odd_ticks or first_line.lstrip().startswith(("]", "--")):
            first_tick = text.index("`") if odd_ticks else 0
            eol = text.find("\n", first_tick)
            lead = len(text) if eol < 0 else eol + 1
            line_end = len(text) if eol < 0 else eol
            if odd_ticks and line_end - first_tick >= _LONG_LINE:
                cut = text.find(_SENTENCE_BOUNDARY, first_tick, line_end)
                while cut >= 0 and text[: cut + len(_SENTENCE_BOUNDARY)].count("`") % 2 == 0:
                    cut = text.find(_SENTENCE_BOUNDARY, cut + 1, line_end)
                if cut >= 0:
                    lead = cut + len(_SENTENCE_BOUNDARY)
    if js[run[-1][1] : run[-1][1] + len(_JOIN)] == _JOIN:
        if odd_ticks:
            last_tick = text.rindex("`")
            tail = text.rfind("\n", 0, last_tick) + 1
            if last_tick - tail >= _LONG_LINE:
                cut = text.rfind(_SENTENCE_BOUNDARY, tail, last_tick)
                while cut >= 0 and text[: cut + len(_SENTENCE_BOUNDARY)].count("`") % 2:
                    cut = text.rfind(_SENTENCE_BOUNDARY, tail, cut)
                if cut >= 0:
                    tail = cut + len(_SENTENCE_BOUNDARY)
        else:
            seg = _last_sentence_start(text)
            if "[" in text[seg:] or "--" in text[seg:] or "coordinator-invoke" in text[seg:] or (not text.endswith("\n") and "\n" in text):
                tail = seg
    return lead, max(lead, tail)


def _last_sentence_start(text: str) -> int:
    """Index where the last sentence of ``text``'s last line starts; the line start when it is short or holds no boundary."""
    line_start = text.rfind("\n") + 1
    if len(text) - line_start < _LONG_LINE:
        return line_start
    cut = text.rfind(_SENTENCE_BOUNDARY, line_start)
    return line_start if cut < 0 else cut + len(_SENTENCE_BOUNDARY)


_LAND_RUN_COMMAND = re.compile(rf"^coordinator-invoke {re.escape(LAND_RUN_OP)} --params-file ", re.M)


def _before_land_run_command(text: str, lead: int, tail: int) -> int:
    """``tail`` cut back to the start of the line holding the land_run command, so the command and what follows
    it stay inline beside the params carrier instead of moving into a staged file; ``tail`` when the command
    is not in ``text[lead:tail]``."""
    m = _LAND_RUN_COMMAND.search(text, lead, tail)
    return tail if m is None else m.start()


def _literal_runs(js: str, literals: list[tuple[int, int]] | None = None) -> list[list[tuple[int, int]]]:
    """Runs of single-quoted literals joined by ` + `, as span lists."""
    spans = [(s, e) for s, e in (_scan_literals(js) if literals is None else literals) if js[s] == "'"]
    runs: list[list[tuple[int, int]]] = []
    for span in spans:
        if runs and js[runs[-1][-1][1] : span[0]] == _JOIN:
            runs[-1].append(span)
        else:
            runs.append([span])
    return runs


def bind_script_literals(js: str) -> str:
    """``js`` with each literal run that names a portable engine command rewritten bound (`bind_engine_commands`).

    For a script delivered whole to an agent with no staging (plan route, re-verify, resume). The run is
    re-encoded as one literal, since the bound form carries quotes on Windows. Trap: a run with an escape
    `_decode` does not know stays as written, bare; so does a command inside a template literal.
    """
    out: list[str] = []
    last = 0
    for run in _literal_runs(js):
        texts = [_decode(js[s + 1 : e - 1]) for s, e in run]
        if any(t is None for t in texts):
            continue
        text = "".join(texts)  # type: ignore[arg-type]
        if not needs_binding(text):
            continue
        out.append(js[last : run[0][0]])
        out.append(_js_string_literal(bind_engine_commands(text, backend=STAGED_BACKEND)))
        last = run[-1][1]
    out.append(js[last:])
    return "".join(out)


#: Names the delivered script is read by spelling: the twin writer, the resume reader and the tier hook.
# external-constraint: `checkpoint_stamp.script_run_base` reads `let _runBase = ` out of the delivered script by spelling.
_DELIVERED_RESERVED = frozenset({"_STAGED_INLINE", "_STAGED_RESUME", "_RUN_TOKEN", "__agentTier", "_runBase"})


#: A hoisted-const declaration line: the composer keeps its spaces for the tests that split it, so only delivery minifies it.
_DECL_LINE = re.compile(r"\s*const (?:_PFC?\d+|_BB\d+) = ")


#: external-constraint: `grind-row check --manifest` parses these two constants out of the delivered script as JSON.
_JSON_CONSTS = ("const QUEUE_GRIND_MANIFEST = ", "const BATCHES = ")


def _delivered_protected(line: str) -> bool:
    """A line the delivery compaction returns verbatim: the staged-inline slot, the tier hook's one-line function and the grind script's JSON constants."""
    return line.rstrip("\r\n") == STAGED_INLINE_SLOT or "function __agentTier(" in line or line.startswith(_JSON_CONSTS)


_MANIFEST_MARKER = "// coordinator:ask-run-manifest v1 "
_RUN_DIR = re.compile(r"([^/\s]+)/manifest\.json$")
_MIN_RUN_ID_USES = 4
_RUN_ID_MIN_LEN = 12
_MIN_WORD_LEN = 4
#: Bytes a const line costs beyond its literal (`const _a=;\n`) and a use's replacement name after shortening.
_WORD_DECL_COST = 9
_MIN_WORD_SAVING = 40
_SAFE_BEFORE = frozenset("(,[{=:?;+|&<>")
_SAFE_AFTER = frozenset("),]};:?+=<>|&")
#: A literal the workflow hooks read from the script text (an agent's type or model), so it stays a literal.
_HOOK_READ_BEFORE = re.compile(r"(?:agentType|subagent_type|model)\s*:\s*$")
#: A path another program reads from the script text, never rewritten.
_WHOLE_PATH = ".workflow.mjs"


def _prev_sig_char(js: str, i: int) -> str:
    i -= 1
    while i >= 0 and js[i] in " \t\n":
        i -= 1
    return js[i] if i >= 0 else ""


def _next_sig_char(js: str, i: int) -> str:
    while i < len(js) and js[i] in " \t\n":
        i += 1
    return js[i] if i < len(js) else ""


def _is_key_or_case(js: str, a: int, b: int) -> bool:
    """True when the literal ``js[a:b]`` is an object key (`{` or `,` before, `:` after) or a `case` label."""
    if _next_sig_char(js, b) == ":" and _prev_sig_char(js, a) in "{,":
        return True
    head = js[max(0, a - 24) : a]
    return head.rstrip().endswith("case") or _HOOK_READ_BEFORE.search(head) is not None


_IDENT_CHAR = re.compile(r"[\w$]")


def _spaced(js: str, a: int, b: int, new: str) -> str:
    """``new`` as the replacement of the literal ``js[a:b]``, padded with a space on a side where it would fuse
    with a neighbouring identifier character: a literal is its own token, so minified ``return'x'`` is legal,
    but the identifier taking its place is not (``return_W13`` is one undeclared name)."""
    if a > 0 and _IDENT_CHAR.match(js[a - 1]) and _IDENT_CHAR.match(new[:1]):
        new = " " + new
    if b < len(js) and _IDENT_CHAR.match(js[b]) and _IDENT_CHAR.match(new[-1:]):
        new += " "
    return new


def share_literals(js: str) -> str:
    """``js`` with the run id and the `typeof` words spelled once each, as consts declared ahead of the manifest marker line.

    Only an ask script (one carrying the marker line) is touched. A quoted literal holding the run id becomes a
    `+` chain over the const, parenthesised when its neighbours bind tighter than `+`; a template's static text
    takes `${const}`; an object key, a `case` label, a `.workflow.mjs` path, a comment and a regex keep their
    spelling. A bare `'string'`, `'object'`, `'undefined'` or `'function'` literal becomes its const. Nothing
    before the declaration is rewritten.
    """
    at = js.find(_MANIFEST_MARKER)
    if at < 0:
        return js
    eol = js.find("\n", at)
    marker = js[at : len(js) if eol < 0 else eol]
    m = _RUN_DIR.search(marker)
    run_id = m.group(1) if m else ""
    if len(run_id) < _RUN_ID_MIN_LEN:
        run_id = ""
    spans, dead = _scan(js)
    after = [(a, b) for a, b in spans if a > at]
    taken = set(re.findall(r"(?<![\w$])_[\w$]*", js))

    def fresh(stem: str) -> str:
        name = stem
        while name in taken:
            name += "_"
        taken.add(name)
        return name

    edits: list[tuple[int, int, str]] = []
    decls: list[str] = []
    words: dict[str, int] = {}
    for a, b in after:
        text = js[a + 1 : b - 1]
        if text not in words and (
            len(text) < _MIN_WORD_LEN or "\\" in text or "\n" in text or "'" in text or '"' in text or run_id and run_id in text
        ):
            words[text] = -1
        if words.get(text, 0) >= 0 and not _is_key_or_case(js, a, b):
            words[text] = words.get(text, 0) + 1
    word_name = {
        w: fresh(f"_W{k}")
        for k, w in enumerate(w for w, n in words.items() if n * (len(w) - 1) - len(w) - _WORD_DECL_COST >= _MIN_WORD_SAVING)
    }
    run_name = ""
    if run_id and sum(js[a + 1 : b - 1].count(run_id) for a, b in after) + sum(
        js[a:b].count(run_id) for a, b in dead if js[a] == "`" and a > at
    ) >= _MIN_RUN_ID_USES:
        run_name = fresh("_RUNID")
    if not word_name and not run_name:
        return js
    for a, b in after:
        text = js[a + 1 : b - 1]
        if text in word_name and not _is_key_or_case(js, a, b):
            edits.append((a, b, _spaced(js, a, b, word_name[text])))
            continue
        if not run_name or run_id not in text or _WHOLE_PATH in text or _is_key_or_case(js, a, b):
            continue
        q = js[a]
        parts = text.split(run_id)
        pieces = [x for k, part in enumerate(parts) for x in ((run_name,) if k else ()) + ((q + part + q,) if part else ())]
        expr = "+".join(pieces)
        if len(pieces) > 1 and not (
            _prev_sig_char(js, a) in _SAFE_BEFORE and _next_sig_char(js, b) in _SAFE_AFTER
        ):
            expr = "(" + expr + ")"
        edits.append((a, b, _spaced(js, a, b, expr)))
    if run_name:
        for ts, te in _top_level_templates(dead, js):
            if ts < at or run_id not in js[ts:te]:
                continue
            for sa, sb in _template_segments(js, ts, te) or ():
                seg = js[sa:sb]
                if run_id in seg and "\\" not in seg:
                    edits.append((sa, sb, seg.replace(run_id, "${" + run_name + "}")))
    edits.sort()
    out: list[str] = []
    last = 0
    for a, b, new in edits:
        if a < last:
            return js
        out.append(js[last:a])
        out.append(new)
        last = b
    out.append(js[last:])
    body = "".join(out)
    if run_name:
        decls.append(f"const {run_name}={_js_string_literal(run_id)};\n")
    decls.extend(f"const {name}={_js_string_literal(w)};\n" for w, name in word_name.items())
    line = body.rfind("\n", 0, at) + 1
    return body[:line] + "".join(decls) + body[line:]


@functools.lru_cache(maxsize=2)
def compact_delivered(js: str) -> str:
    """``js`` with its object keys bare, its removable code spaces dropped and its remaining `_` names shortened.

    Runs on the delivered text only, so composer-time tests keep reading `_PF` consts and JSON schemas as composed.
    """
    from coordinator_core.ops.dispatch_emit import script_minify, script_rename

    js = share_literals(js)
    js = script_minify.unquote_keys(js, _delivered_protected)
    js = script_minify.minify_code(js, lambda line: _DECL_LINE.match(line) is None or _delivered_protected(line))
    return script_rename.shorten_identifiers(js, _DELIVERED_RESERVED)


def deliver_script(js: str) -> str:
    """Bind literals and pin tiers, including the compiler's two approved S plan sites."""
    from coordinator_core.hooks.block_workflow_unmodeled_agent import agent_tier_table, _pin_agent_tiers
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    if admission.is_delivered(js):
        return js
    marker = admission.compiler_marker(js)
    bound = bind_script_literals(bind_settings_home(js))
    if marker:
        pinned, _, sites = _pin_agent_tiers(bound, agent_tier_table(), marker=marker,
                                           size_argument="_gate.tshirt==='S'?2:0")
        body, separator, helper = pinned.rpartition("\nfunction __agentTier(")
        pinned = compact_delivered(body) + separator + helper if separator else compact_delivered(pinned)
    else:
        pinned, _, sites = _pin_agent_tiers(compact_delivered(bound), agent_tier_table())
    return admission.delivered_source(js, pinned, sites)


#: The rewrite the writer applies to a composed script before delivering it; None measures the composed text.
_WRITTEN_FORM: "contextvars.ContextVar[Callable[[str], str] | None]" = contextvars.ContextVar("written_form", default=None)


def delivered_size(js: str) -> int:
    """UTF-8 byte count of ``js`` as delivered, in the form `measured_as` names."""
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    form = _WRITTEN_FORM.get()
    return len(deliver_script(js if form is None else admission.carry(js, form(js))).encode("utf-8"))


def measured_as(form: Callable[[str], str], compose: Callable[..., str]) -> Callable[..., str]:
    """``compose`` with `delivered_size` measuring ``form(script)``.

    Trap: ``form`` must be the writer's own pre-delivery rewrite, else `compact_delivered` misses and runs twice.
    """

    def run(*args, **kwargs) -> str:
        token = _WRITTEN_FORM.set(form)
        try:
            return compose(*args, **kwargs)
        finally:
            _WRITTEN_FORM.reset(token)

    return run


_TEMPLATE_ESCAPES = {"\\": "\\", "`": "`", "$": "$", "{": "{", "n": "\n", "t": "\t"}


def _template_decode(raw: str) -> str | None:
    """The text a template literal's static ``raw`` segment denotes, or None on a raw CR or an escape not decoded."""
    if "\r" in raw:
        return None
    for m in _ESC.finditer(raw):
        if m.group(1) not in _TEMPLATE_ESCAPES:
            return None
    return _ESC.sub(lambda m: _TEMPLATE_ESCAPES[m.group(1)], raw)


def _template_encode(text: str) -> str:
    """``text`` as the raw body of a template literal."""
    return text.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")


def _skip_template(js: str, i: int) -> int:
    """Index just past the template literal whose body starts at ``i``, or -1 when unterminated."""
    n = len(js)
    while i < n:
        c = js[i]
        if c == "\\":
            i += 2
        elif c == "`":
            return i + 1
        elif c == "$" and js.startswith("{", i + 1):
            i = _skip_expr(js, i + 2)
            if i < 0:
                return -1
        else:
            i += 1
    return -1


def _skip_expr(js: str, i: int) -> int:
    """Index just past the `}` closing the `${` expression whose body starts at ``i``, or -1 when unmatched."""
    n, depth = len(js), 0
    while i < n:
        c = js[i]
        if c in "'\"":
            i = string_end(js, i + 1, c) + 1
        elif c == "`":
            i = _skip_template(js, i + 1)
            if i < 0:
                return -1
        elif c == "{":
            depth, i = depth + 1, i + 1
        elif c == "}":
            if depth == 0:
                return i + 1
            depth, i = depth - 1, i + 1
        else:
            i += 1
    return -1


_TEMPLATE_SEGMENT_EDGE = re.compile(r"\\|\$\{")


def _template_segments(js: str, start: int, end: int) -> list[tuple[int, int]] | None:
    """Raw spans of the static segments of the template ``js[start:end]``, split at each `${...}`; None when unparseable."""
    segs: list[tuple[int, int]] = []
    i, seg_a, stop = start + 1, start + 1, end - 1
    while (edge := _TEMPLATE_SEGMENT_EDGE.search(js, i, end)) and edge.start() < stop:
        i = edge.start()
        if js[i] == "\\":
            i += 2
        else:
            segs.append((seg_a, i))
            i = _skip_expr(js, i + 2)
            if i < 0 or i > stop:
                return None
            seg_a = i
    segs.append((seg_a, stop))
    return segs


def _top_level_templates(dead: list[tuple[int, int]], js: str) -> list[tuple[int, int]]:
    """Template literal spans not nested inside another template's `${}`, in script order."""
    out: list[tuple[int, int]] = []
    reach = 0
    for s, e in sorted(dead):
        if s < reach:
            continue
        reach = e
        if js[s] == "`" and not _is_tagged(js, s):
            out.append((s, e))
    return out


_KEYWORDS_BEFORE_TEMPLATE = frozenset(
    {"return", "typeof", "case", "yield", "await", "in", "of", "else", "do", "void", "delete", "new", "throw", "instanceof"}
)


def _is_tagged(js: str, start: int) -> bool:
    """True when the backtick at ``start`` follows an expression, making it a tagged template whose
    cooked/raw semantics splicing ``${pointer}`` would change."""
    i = start
    while i > 0 and js[i - 1].isspace():
        i -= 1
    if i == 0:
        return False
    prev = js[i - 1]
    if prev in ")]":
        return True
    if prev.isalnum() or prev in "_$":
        j = i
        while j > 0 and (js[j - 1].isalnum() or js[j - 1] in "_$"):
            j -= 1
        return js[j:i] not in _KEYWORDS_BEFORE_TEMPLATE
    return False


_OBJECT_OPENERS = frozenset("(,:=[?!&|")
#: The only characters `_in_object_literal` and `_property_keys` act on, so a scan jumps from one to the next.
_BRACES = re.compile(r"[{}]")
_KEY_STOPS = re.compile(r"[{(\[})\]?:,]")


def _in_object_literal(js: str, skips: list[tuple[int, int]], starts: list[int]) -> set[int]:
    """The subset of ``starts`` that sit inside an object literal's braces (a `{` after `( , : = [ ? ! & |`, `...` or
    `return`), not a block's. Trap: such a literal is a data value, often serialized into an agent's params, so
    staging it swaps the value for a pointer sentence (a run's `script_path`, refused as a foreign run token)."""
    out: set[int] = set()
    want = sorted(starts)
    stack: list[bool] = []
    spans = sorted(skips)
    si = wi = i = 0
    n = len(js)
    while wi < len(want):
        if i >= want[wi]:
            if i == want[wi] and any(stack):
                out.add(i)
            wi += 1
            continue
        while si < len(spans) and spans[si][1] <= i:
            si += 1
        if si < len(spans) and spans[si][0] <= i:
            i = spans[si][1]
            continue
        if i >= n:
            break
        nxt = want[wi]
        stop = min(nxt, spans[si][0] if si < len(spans) else n)
        while i < stop:
            m = _BRACES.search(js, i, stop)
            if m is None:
                i = stop
                break
            i = m.start()
            if js[i] == "{":
                j = i
                while j > 0 and js[j - 1].isspace():
                    j -= 1
                stack.append(j == 0 or js[j - 1] in _OBJECT_OPENERS or js.endswith(("...", "return"), 0, j))
            elif stack:
                stack.pop()
            i += 1
    return out


_PROSE = re.compile(r"\S\s+\S")


#: Decoded bytes from which a literal is text whatever its shape: no id, path or op name approaches it.
LONG_TEXT_BYTES = 4096


def is_long_text(text: str) -> bool:
    """True when ``text`` is at least `LONG_TEXT_BYTES` of UTF-8: a body that long is content, never a token the script compares."""
    return len(text) * 4 >= LONG_TEXT_BYTES and len(text.encode("utf-8")) >= LONG_TEXT_BYTES


def is_prompt_prose(text: str) -> bool:
    """True when ``text`` reads as prose (two whitespace-separated words) or is long text. A run id, path, op name or
    other short single token is a data constant the script passes or compares, never prompt text, so it is never staged."""
    return _PROSE.search(text) is not None or is_long_text(text)


def data_run_starts(js: str, runs: list[list[tuple[int, int]]], scan: tuple | None = None) -> set[int]:
    """Start offsets of the ``runs`` that sit inside an object literal (a data value, never prompt text); ``scan`` is `_scan(js)` when the caller holds it."""
    literals, dead = _scan(js) if scan is None else scan
    return _in_object_literal(js, [*literals, *dead], [run[0][0] for run in runs])


_IDENT_BEFORE = re.compile(r"[A-Za-z_$][\w$]*\s*$")


def _property_keys(js: str, skips: list[tuple[int, int]], starts: list[int]) -> dict[int, str]:
    """The property name each of ``starts`` is the value (or part of the value expression) of, for those that sit in an
    object literal's property value reached only through parentheses, brackets and `?:` branches; a start inside a
    block, a call's own object argument key position or outside any object is absent."""
    out: dict[int, str] = {}
    want = sorted(starts)
    spans = sorted(skips)
    stack: list[list] = []  # [kind, key, open `?` count]
    si = wi = i = 0
    n = len(js)

    def resolve() -> str | None:
        for frame in reversed(stack):
            if frame[0] == "obj":
                return frame[1]
            if frame[0] == "blk":
                return None
        return None

    while wi < len(want):
        if i >= want[wi]:
            if i == want[wi]:
                key = resolve()
                if key is not None:
                    out[i] = key
            wi += 1
            continue
        while si < len(spans) and spans[si][1] <= i:
            si += 1
        if si < len(spans) and spans[si][0] <= i:
            i = spans[si][1]
            continue
        if i >= n:
            break
        stop = min(want[wi], spans[si][0] if si < len(spans) else n)
        while i < stop:
            m = _KEY_STOPS.search(js, i, stop)
            if m is None:
                i = stop
                break
            i = m.start()
            c = js[i]
            top = stack[-1] if stack else None
            if c == "{":
                j = i
                while j > 0 and js[j - 1].isspace():
                    j -= 1
                is_obj = j == 0 or js[j - 1] in _OBJECT_OPENERS or js.endswith(("...", "return"), 0, j)
                stack.append(["obj" if is_obj else "blk", None, 0])
            elif c == "(":
                stack.append(["par", None, 0])
            elif c == "[":
                stack.append(["brk", None, 0])
            elif c in "})]" and stack:
                stack.pop()
            elif top is not None and top[0] == "obj":
                if c == "?":
                    nxt = js[i + 1 : i + 2]
                    if nxt == "?":
                        i += 1
                    elif not (nxt == "." and not js[i + 2 : i + 3].isdigit()):
                        top[2] += 1
                elif c == ":":
                    if top[2]:
                        top[2] -= 1
                    else:
                        m = _IDENT_BEFORE.search(js, max(0, i - 64), i)
                        top[1] = m.group(0).rstrip() if m else None
                elif c == ",":
                    top[1], top[2] = None, 0
            i += 1
    return out


#: Reads of a property that decide something: a comparison, a membership or pattern test, a split or a parse.
_BRANCHED_READ = re.compile(
    r"\s*(?:(?:===|!==|==|!=)(?!=)(?!\s*(?:null|undefined|void 0)(?![\w$]))"
    r"|\.(?:includes|startsWith|endsWith|match|matchAll|test|split|indexOf|lastIndexOf|search|replace|replaceAll|localeCompare)\b)"
)
_COMPARED_BEFORE = re.compile(r"(?:===|!==|==|!=)\s*$")
_MEMBER_PATH_TAIL = re.compile(r"[\w$?.\[\]]*$")


_WORD_CHAR = re.compile(r"[\w$]")


def _name_hits(js: str, name: str) -> Iterator[int]:
    """Offsets of ``name`` in ``js`` where neither neighbour is a word character or `$`."""
    width, n = len(name), len(js)
    at = js.find(name)
    while at >= 0:
        end = at + width
        if (at == 0 or _WORD_CHAR.match(js, at - 1) is None) and (end >= n or _WORD_CHAR.match(js, end) is None):
            yield at
        at = js.find(name, at + 1)


def _key_is_content_only(js: str, key: str, skips: list[tuple[int, int]]) -> bool:
    """True when every use of the name ``key`` in ``js`` code is a property definition (`key:`) or a member read
    (`.key`) whose value is neither compared with, tested against nor parsed. Trap: a shorthand property, a
    destructured name or a bare variable of that name is a use this cannot follow, so the key is not content-only."""
    spans = sorted(skips)
    starts = [s for s, _ in spans]
    width = len(key)
    for at in _name_hits(js, key):
        k = bisect_right(starts, at) - 1
        if k >= 0 and spans[k][1] > at:
            continue
        before, after = js[max(0, at - 80) : at], js[at + width : at + width + 40]
        if before.endswith(".") or before.endswith("?."):
            if _MEMBER_PATH_TAIL.sub("", before).rstrip().endswith("typeof"):
                continue  # a type test never reads the text
            if _BRANCHED_READ.match(after) or _COMPARED_BEFORE.search(before[:-1].rstrip()):
                return False
        elif not after.lstrip().startswith(":"):
            return False
    return True


#: Property names whose string values are guidance an agent reads, never a record field a script or op matches on.
TEXT_VALUE_KEYS = frozenset({"next_action", "note", "evidence", "summary", "description", "blocked_reason"})


def text_value_starts(
    js: str, runs: list[list[tuple[int, int]]], keys: frozenset[str], scan: tuple | None = None
) -> set[int]:
    """The subset of ``data_run_starts`` that is content: the run is (part of) the value of a property named in ``keys``,
    and the script never compares, tests or parses that property's value (`_key_is_content_only`), so staging
    the text to a pointer changes only what an agent reads. ``scan`` is `_scan(js)` when the caller holds it."""
    literals, dead = _scan(js) if scan is None else scan
    skips = [*literals, *dead]
    found = _property_keys(js, skips, [run[0][0] for run in runs])
    safe: dict[str, bool] = {}
    out: set[int] = set()
    for start, key in found.items():
        if key not in keys:
            continue
        if key not in safe:
            safe[key] = _key_is_content_only(js, key, skips)
        if safe[key]:
            out.add(start)
    return out


def _own_line_edges(
    text: str, lead: int, tail: int, after_operand: bool, before_operand: bool = False,
) -> tuple[int, int] | None:
    """``(lead, tail)`` snapped so the inline text before the staged body is empty or ends in a newline and the body
    ends on a line boundary; ``None`` when no whole line is left to stage. ``after_operand``: a dynamic operand
    sits directly before the run, so its line (the run's first) stays inline. ``before_operand``: one sits directly
    after it, so a last line without a newline stays inline."""
    if (lead and not text[:lead].endswith("\n")) or (not lead and after_operand):
        nl = text.find("\n", lead)
        if nl < 0 or nl + 1 > tail:
            return None
        lead = nl + 1
    if tail < len(text) or (before_operand and not text.endswith("\n") and "\n" in text[lead:tail]):
        tail = text.rfind("\n", 0, tail) + 1
    return (lead, tail) if tail > lead else None


def stage_literal_runs(js: str, name: str, stager: Stager, *, floor: int = MIN_STAGE_BYTES) -> str:
    """``js`` with each large static run of at least ``floor`` bytes replaced by its pointer literal.

    A run is single-quoted literals joined by ` + `, or the static text of a template literal between its
    `${}` expressions (spliced back as `${pointer}`); double-quoted literals (JSON schemas) are never
    staged. The first run is staged as ``name``, later ones as ``name-2``, ``name-3`` in script order.
    """
    literals, dead = _scan(js)
    edits: list[tuple[int, int, Callable[[str], str]]] = []
    runs = _literal_runs(js, literals)
    data = _in_object_literal(js, [*literals, *dead], [run[0][0] for run in runs])
    for run in runs:
        if run[0][0] in data:
            continue
        texts = [_decode(js[s + 1 : e - 1]) for s, e in run]
        if any(t is None for t in texts):
            continue
        text = "".join(texts)  # type: ignore[arg-type]
        if not is_prompt_prose(text):
            continue
        lead, tail = _code_span_edges(js, run, text)
        tail = _before_land_run_command(text, lead, tail)
        after_operand = js[max(0, run[0][0] - len(_JOIN)) : run[0][0]] == _JOIN
        if lead == 0 and after_operand:
            lead = len(text[:tail]) - len(text[:tail].lstrip())
        before_operand = js[run[-1][1] : run[-1][1] + len(_JOIN)] == _JOIN
        edges = _own_line_edges(text, lead, tail, after_operand, before_operand)
        if edges is None:
            continue
        lead, tail = edges
        body = text[lead:tail]
        if len(body.encode("utf-8")) < floor and not needs_binding(body):
            continue

        def build(nm: str, text=text, lead=lead, tail=tail, body=body) -> str:
            parts = [_js_string_literal(text[:lead])] if lead else []
            parts.append(stager(nm, body))
            if tail < len(text):
                parts.append(_js_string_literal(text[tail:]))
            return _JOIN.join(parts)

        edits.append((run[0][0], run[-1][1], build))
    for ts, te in _top_level_templates(dead, js):
        segs = _template_segments(js, ts, te)
        for a, b in segs or ():
            text = _template_decode(js[a:b])
            if text is None:
                continue
            lead, tail = 0, len(text)
            if text.count("`") % 2:
                if a > ts + 1:
                    eol = text.find("\n", text.index("`"))
                    lead = len(text) if eol < 0 else eol + 1
                if b < te - 1:
                    tail = text.rfind("\n", 0, text.rindex("`")) + 1
                tail = max(lead, tail)
            elif b < te - 1 and not text.endswith("\n") and "\n" in text:
                tail = text.rfind("\n") + 1
            tail = _before_land_run_command(text, lead, tail)
            if lead == 0 and a > ts + 1:
                lead = len(text[:tail]) - len(text[:tail].lstrip())
            edges = _own_line_edges(text, lead, tail, a > ts + 1)
            if edges is None:
                continue
            lead, tail = edges
            body = text[lead:tail]
            if len(body.encode("utf-8")) < floor:
                continue

            def build_t(nm: str, text=text, lead=lead, tail=tail, body=body) -> str:
                return _template_encode(text[:lead]) + "${" + stager(nm, body) + "}" + _template_encode(text[tail:])

            edits.append((a, b, build_t))
    edits.sort(key=lambda t: t[0])
    out: list[str] = []
    last = 0
    for k, (s, e, make) in enumerate(edits, 1):
        out.append(js[last:s])
        out.append(make(name if k == 1 else f"{name}-{k}"))
        last = e
    out.append(js[last:])
    return "".join(out)


# Public names for cross-module callers (ask_compose, the bytes probe).
decode_literal = _decode
literal_runs = _literal_runs


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
