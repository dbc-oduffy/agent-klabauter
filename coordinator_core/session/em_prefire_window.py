"""EM pre-fire survey window: un-exempt main-thread tool calls since the last genuine user record.

State lives at `<session hub>/<sid>/em-prefire.json`, beside `em-turns.json`. `advance` reads only
transcript bytes appended since the stored offset, never the whole file, and spawns nothing.

Negative-spec:
  - No full-transcript walk: a pending delta over `em_turn_count.READ_CAP` jumps the offset to the
    tail and marks the record `partial` (counts are then a floor).
  - A subagent record (`isSidechain`) is never counted, and never opens or disarms a window.
  - A window is disarmed by a `Skill` load from the closed `DISARM_SKILLS` tuple, or by loading or
    naming at window open a skill declaring `engine-role: none`; a prefix match on `coordinator:`
    is refused, so any other skill (e.g. `plan`) leaves the window armed.
  - A lifecycle verb counts toward no budget only as an invocation (`lifecycle_op`); a mention counts.
"""

from __future__ import annotations

import functools
import json
import os
import re
from pathlib import Path
from typing import Optional

from coordinator_core import warp_fire
from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME
from coordinator_core.session import record_homes
from coordinator_core.session.em_turn_count import READ_CAP, save_state
from coordinator_core.session.skill_engine_role import is_engine_free_skill, is_harness_block, prompt_invokes_engine_free_skill
from coordinator_core import request_cwd

# Repo-relative, forward-slash form: compared against `_rel()` output, never a filesystem path.
_REL_WARP = record_homes.home_dir("", "warp").replace(os.sep, "/")
_REL_SIZINGS = record_homes.home_dir("", "sizings").replace(os.sep, "/")

COUNTED_TOOLS = ("Read", "Grep", "Glob", "Bash")
OPENING_TEXT_CAP = 8 * 1024

# Pickup, handoff, review, close-out and lesson-emit class skills of DoE coordinator/skills; exact names only.
# A skill declaring `engine-role: none` disarms too, through `skill_engine_role`.
DISARM_SKILLS = (
    "pickup",
    "handoff",
    "review",
    "parallel-code-review",
    "enrich-and-review",
    "quick-wrap",
    "workstream-complete",
    "finishing-a-development-branch",
    "learn-lessons",
)

EXEMPT_PATH_SEGMENTS = ("/state/warp/", "/.coordinator-local/", "/cross-repo/inbox/")

_STATE_FILENAME = "em-prefire.json"
_USER_MARK = b'"role":"user"'
_ASSISTANT_MARK = b'"role":"assistant"'
_TOOL_USE_MARK = b'"tool_use"'
_ASSIGN_RE = re.compile(r"""\s*[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S*)""")
_TOKEN_RE = re.compile(r"""\s*("[^"]*"|'[^']*'|\S+)""")
# A chained or substituted tail could run a survey behind the exempt CLI; such a command counts.
_CHAIN_RE = re.compile(r"[;&|`<>\n]|\$\(")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")
# Engine lifecycle and comms verbs: an invocation is not survey, so it counts toward no budget.
LIFECYCLE_OPS = (
    "sizing.supersede",
    "memo.transition",
    "workflow.revise",
    "workflow.cancel",
    "baton.awaiting_gate_recheck",
    "roadmap.plan_gate",
    "handoff.append_session_ledger",
)
DESCRIBE_SUFFIX = "--describe"
_OP_NAME_RE = re.compile(r"^[a-z_]+(\.[a-z_]+)+$")
# Registry namespaces whose ops are post-fire lifecycle verbs; the read-only names inside them stay survey.
_LIFECYCLE_NAMESPACES = ("dispatch", "sizing", "workflow")
_NOT_LIFECYCLE_PREFIXES = ("read_", "pending_", "fire", "validate", "sibling_status", "measured_rev")
_REGISTRY_OP_RE = re.compile(r'^\s*"((?:%s)\.[a-z_]+)"\s*:' % "|".join(_LIFECYCLE_NAMESPACES), re.M)
SIBLING_PROBE_GIT_VERBS =("merge-base", "log")
LIFECYCLE_BINS = (
    "cross-repo-memo",
    "backlog-grind-assemble",
    "baton-assemble",
    "consolidate-assemble",
    "coordinator-assemble",
    "execute-plan-assemble",
    "merge-assemble",
    "orient-assemble",
    "pickup-assemble",
    "plan-assemble",
    "quick-wrap-assemble",
    "review-assemble",
    "roadmap-planning-assemble",
    "sizing-assemble",
    "sprint-planning-assemble",
    "staff-session-assemble",
    "workday-complete-assemble",
    "workday-start-inbox-blitz-assemble",
    "workstream-complete-assemble",
)
_REPLY_PATH_RE = re.compile(r"[\w~./\\:-]*[\w-]\.(?:json|md|yaml|yml|txt)\b")
_WRITTEN_PATH_RE = re.compile(r"[\w~./\\:-]*[\w-]\.(?:py|mjs|js|ts|sh|json|md|yaml|yml|txt)\b")
WRITTEN_CAP = 32
_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_READERS = ("cat", "head", "tail", "jq", "wc", "python", "python3")
_VALUE_FLAGS = ("--params-file", "--params", "--repo-root")
_INVOKERS =("coordinator-invoke", "invoke")
_PYTHONS = re.compile(r"^python[0-9.]*(\.exe)?$")
PUBLISH_GIT_VERBS = ("merge-tree", "commit-tree", "push", "fetch")
PUBLISH_CLONE_GIT_VERBS = ("checkout", "switch", "reset", "clean")
_PUBLISH_CLONE_RE = re.compile(r"(^|/)scratch/[^/\s]*-pub(/|$)")
# `2>&1` and a closing `| tail -N`/`| head -N` only trim a segment's own output, so they do not
# turn an exempt push or fetch into survey; any other pipe still counts.
_OUTPUT_TAIL_RE = re.compile(
    r"\s+2>&1(?=\s*(?:\||&&|;|\n|$))|\s*\|\s*(?:tail|head)(?:\s+-n)?\s+-?\d+\s*(?=&&|;|\n|$)"
)
_LITERAL_BINS = tuple(
    f"${{COORDINATOR_SETTINGS_HOME:-{base}/{name}}}/bin/"
    for name in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)
    for base in ("${CLAUDE_HOME:-$HOME}", "$HOME")
)


def state_path(repo_root, sid: str) -> Path:
    """`em-prefire.json` beside the session's `xs-lane.json`; raises when the hub is unresolvable."""
    from coordinator_core.session import xs_lane_budget

    return xs_lane_budget.lane_path(repo_root, sid).with_name(_STATE_FILENAME)


def fresh_state(offset: int = 0) -> dict:
    return {
        "offset": offset,
        "window": 0,
        "opening": "",
        "pre": [],
        "all": [],
        "fired": False,
        "disarmed": False,
        "revised": False,
        "fire_seen": False,
        "fires": 0,
        "test_used": False,
        "landings": {},
        "asm": [],
        "named": [],
        "written": [],
        "task_key": "",
    }


def load_state(path, transcript_path) -> dict:
    """The stored record; absent starts at offset 0, malformed resets at the transcript tail."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return fresh_state()
    except OSError:
        return fresh_state(_tail(transcript_path))
    try:
        rec = json.loads(raw)
    except ValueError:
        return fresh_state(_tail(transcript_path))
    if (
        not isinstance(rec, dict)
        or not isinstance(rec.get("offset"), int)
        or isinstance(rec.get("offset"), bool)
        or rec["offset"] < 0
        or not isinstance(rec.get("pre"), list)
        or not isinstance(rec.get("all"), list)
        or not isinstance(rec.get("landings"), dict)
    ):
        return fresh_state(_tail(transcript_path))
    base = fresh_state()
    base.update(rec)
    return base


def _tail(transcript_path) -> int:
    try:
        return os.stat(transcript_path).st_size
    except OSError:
        return 0


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def path_exempt(path: object, opening: str) -> bool:
    """True for a path under a recorded-artifact directory, or one named verbatim in the window's opening text."""
    if not isinstance(path, str) or not path:
        return False
    norm = _norm(path)
    padded = "/" + norm.lstrip("/")
    if any(seg in padded for seg in EXEMPT_PATH_SEGMENTS):
        return True
    if not opening or not norm.strip("./"):
        return False
    return any(
        re.search(r"(?<![\w./-])" + re.escape(cand) + r"(?![\w/-])", text)
        for cand, text in ((norm, _norm(opening)), (path, opening))
    )


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _first_command_token(command: str) -> tuple[str, str]:
    """(first token after `VAR=value` assignments, the text after it)."""
    pos = 0
    while True:
        m = _ASSIGN_RE.match(command, pos)
        if not m or not command[m.end():m.end() + 1].isspace():
            break
        pos = m.end()
    m = _TOKEN_RE.match(command, pos)
    return (_unquote(m.group(1)), command[m.end():]) if m else ("", "")


def is_settings_bin_cli(command: object, settings_home: Optional[str]) -> bool:
    """True when the command's first token (after `VAR=value` assignments) is a CLI under settings-home `bin/`."""
    if not isinstance(command, str):
        return False
    first, rest_of_command = _first_command_token(command)
    if _CHAIN_RE.search(rest_of_command):
        return False
    token = _norm(first)
    prefixes = list(_LITERAL_BINS)
    if settings_home:
        prefixes.append(_norm(str(settings_home)).rstrip("/") + "/bin/")
    for prefix in prefixes:
        if token.startswith(prefix):
            rest = token[len(prefix):]
            return bool(rest) and "/" not in rest
    return False


def _plain_args(rest: str) -> Optional[list]:
    """Shell-quote-aware words of a command tail, or None when it chains, substitutes or is unterminated.

    Single quotes are literal (backticks, `;`, `$(` inside are data); inside double quotes only a
    backtick or `$(` is live; outside quotes any of `;&|<>` or a newline chains. A backslash outside
    single quotes escapes the next character, which is how `'\\''` embeds an apostrophe.
    """
    words: list = []
    cur: list = []
    started = False
    i, n = 0, len(rest)
    while i < n:
        ch = rest[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            cur.append(rest[i + 1])
            started = True
            i += 2
        elif ch == "'":
            j = rest.find("'", i + 1)
            if j < 0:
                return None
            cur.append(rest[i + 1:j])
            started = True
            i = j + 1
        elif ch == '"':
            i += 1
            while True:
                if i >= n:
                    return None
                c = rest[i]
                if c == '"':
                    break
                if c == "`" or rest.startswith("$(", i):
                    return None
                if c == "\\" and i + 1 < n and rest[i + 1] in '"\\$`':
                    i += 1
                    c = rest[i]
                cur.append(c)
                i += 1
            started = True
            i += 1
        elif ch in ";&|<>\n`" or rest.startswith("$(", i):
            return None
        elif ch.isspace():
            if started:
                words.append("".join(cur))
                cur, started = [], False
            i += 1
        else:
            cur.append(ch)
            started = True
            i += 1
    if started:
        words.append("".join(cur))
    return words


@functools.lru_cache(maxsize=1)
def lifecycle_ops() -> frozenset:
    """LIFECYCLE_OPS plus every dispatch./sizing./workflow. op in the registry map, so a new receipt verb is covered.

    Reads `ops/_registry_map.py` as text (no import, no spawn); an unreadable map leaves the literal tuple.
    """
    found: set = set(LIFECYCLE_OPS)
    try:
        text = (Path(__file__).resolve().parents[1] / "ops" / "_registry_map.py").read_text(encoding="utf-8")
    except OSError:
        return frozenset(found)
    for name in _REGISTRY_OP_RE.findall(text):
        if not name.split(".", 1)[1].startswith(_NOT_LIFECYCLE_PREFIXES):
            found.add(name)
    return frozenset(found)


_LEAD_CD_RE = re.compile(r"""^\s*cd\s+[^\s;&|<>`$()"'\\]+\s*&&\s*""")
_CAT_SUBST_RE = re.compile(r"""\"\$\(cat\s+(?!-)[^\s;&|<>`$()"'\\~*?\[\]{}]+\)\"""")
_TRIM_TAIL_RE = re.compile(r"[ \t]*(?:2>&1[ \t]*)?\|\s*(?:head|tail)\s+(?:-[cn]\s*\d+|-\d+|\d+)\s*$")


def _strip_harmless_frame(command: str) -> str:
    """Drop one leading `cd <plain path> &&`, a trailing `[2>&1] | head|tail [-c|-n] N`, and turn each
    `"$(cat <plain path>)"` into a literal word; anything else stays and is refused by `_plain_args`."""
    command = _LEAD_CD_RE.sub("", command, count=1)
    command = _TRIM_TAIL_RE.sub("", command, count=1)
    return _CAT_SUBST_RE.sub("FILE", command)


def lifecycle_op(command: object) -> Optional[str]:
    """The lifecycle verb a Bash command invokes, else None.

    An invocation is `cross-repo-memo` / `pickup-assemble` as the executable, or `coordinator-invoke`
    / `python -m coordinator_core.invoke` followed by a LIFECYCLE_OPS verb as its first argument.
    Trap: a verb named anywhere else (grep, cat, echo, a path) is a mention and returns None, as
    does a chained or substituted tail, which could run a survey behind the verb.
    """
    if not isinstance(command, str):
        return None
    first, rest = _first_command_token(_strip_harmless_frame(command))
    if not first:
        return None
    args = _plain_args(rest)
    if args is None:
        return None
    base = _norm(first).rsplit("/", 1)[-1]
    if base.endswith(".py"):
        base = base[:-3]
    if base in LIFECYCLE_BINS:
        return base
    if base == "session-claim-cli":
        return "session-claim-cli.release-artifact" if args[:1] == ["release-artifact"] else None
    if _PYTHONS.match(base):
        if args[:2] != ["-m", "coordinator_core.invoke"]:
            return None
        args = args[2:]
    elif base not in _INVOKERS:
        return None
    kept: list = []
    kept_flags: list = []
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a in _VALUE_FLAGS:
            skip = True
        elif not a.startswith("-"):
            kept.append(a)
        else:
            kept_flags.append(a)
    args = kept
    if not args:
        return None
    if "--describe" in kept_flags:
        return args[0] + DESCRIBE_SUFFIX if _OP_NAME_RE.match(args[0]) else None
    return args[0] if args[0] in lifecycle_ops() else None


def _same_path(a: str, b: str) -> bool:
    a, b = re.sub(r"^(\./)+", "", _norm(a)), re.sub(r"^(\./)+", "", _norm(b))
    return bool(a) and bool(b) and (a == b or a.endswith("/" + b) or b.endswith("/" + a))


def reply_paths(text: object) -> list:
    """File-looking paths an assembler reply names, in order.

    Trap: every such path in any assembler reply (a `brief` lists many) becomes a free read, and
    `_same_path` matches by path suffix.
    """
    if not isinstance(text, str):
        return []
    out: list = []
    for m in _REPLY_PATH_RE.finditer(text):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out[:32]


def _same_written(a: str, b: str) -> bool:
    """Exact match after normalisation, or an absolute path ending in the other (relative) one."""
    a, b = re.sub(r"^(\./)+", "", _norm(a)), re.sub(r"^(\./)+", "", _norm(b))
    if not a or not b:
        return False
    if a == b:
        return True
    a_abs, b_abs = a.startswith("/") or ":" in a[:3], b.startswith("/") or ":" in b[:3]
    rel = b if a_abs else a
    return (a_abs != b_abs) and "/" in rel and (a.endswith("/" + b) if a_abs else b.endswith("/" + a))


def memo_tooling(command: object) -> bool:
    """True when a Bash command's first token (after the harmless frame) is `cross-repo-memo`, whatever its tail."""
    if not isinstance(command, str):
        return False
    first, _ = _first_command_token(_strip_harmless_frame(command))
    base = _norm(first).rsplit("/", 1)[-1]
    return (base[:-3] if base.endswith(".py") else base) == "cross-repo-memo"


def comms_integrity_write(command: object) -> bool:
    """True for one plain `gh issue|pr comment ...` or `git [-C dir] update-ref ...`: a comms or ref-pin write, not survey.

    Trap: a chained or substituted tail could run a survey behind it, so it counts; so does any other gh/git verb.
    """
    if not isinstance(command, str):
        return False
    first, rest = _first_command_token(_strip_harmless_frame(command))
    args = _plain_args(rest)
    if args is None:
        return False
    base = _norm(first).rsplit("/", 1)[-1]
    if base == "gh":
        return args[:2] in (["issue", "comment"], ["pr", "comment"])
    if base != "git":
        return False
    while args[:1] == ["-C"] and len(args) > 1:
        args = args[2:]
    return args[:1] == ["update-ref"]


def named_read(name: object, tool_input: object, named: object, written: object = ()) -> bool:
    """True for a Read of, or one plain cat/head/tail/jq/wc/`python -c` over, only a file an assembler reply named
    or the session wrote this window; `python -m py_compile` is admitted over written files only.

    Trap: a chained or substituted tail, a script file, or any other file-looking argument counts;
    a written file is matched by exact path, not by suffix.
    """
    named = named if isinstance(named, (list, tuple)) else ()
    written = written if isinstance(written, (list, tuple)) else ()
    if not named and not written:
        return False
    inp = tool_input if isinstance(tool_input, dict) else {}
    if name == "Read":
        target = inp.get("file_path")
        return isinstance(target, str) and (
            any(_same_path(target, n) for n in named) or any(_same_written(target, w) for w in written)
        )
    if name != "Bash" or not isinstance(inp.get("command"), str):
        return False
    first, rest = _first_command_token(inp["command"])
    args = _plain_args(rest)
    base = _norm(first).rsplit("/", 1)[-1]
    if args is None or base not in _READERS:
        return False
    is_py = base.startswith("python")
    py_compile = is_py and args[:2] == ["-m", "py_compile"]
    if is_py and "-c" not in args and not py_compile:
        return False
    if named and not py_compile:
        hits = [p for a in args for p in _REPLY_PATH_RE.findall(a)]
        if hits and all(any(_same_path(p, n) for n in named) for p in hits):
            return True
    if not written:
        return False
    if is_py:
        targets = args[2:] if py_compile else [p for a in args for p in _WRITTEN_PATH_RE.findall(a)]
    else:
        targets = [a for a in args if not a.startswith("-") and not a.isdigit()]
    return bool(targets) and all(any(_same_written(t, w) for w in written) for t in targets)


def _segment_exempt(seg: str, state: dict) -> bool:
    seg = seg.strip()
    seg = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*=", "", seg).strip()
    if seg.startswith("$(") and seg.endswith(")"):
        seg = seg[2:-1].strip()
    if not seg or re.search(r"[|<>&`]|\$\(", seg):
        return False
    toks = [_unquote(t) for t in seg.split()]
    if toks[0] == "cd":
        # A cd anywhere is harmless on its own; only a publish-clone cd licenses checkout/reset.
        if len(toks) == 2 and _PUBLISH_CLONE_RE.search(_norm(toks[1])):
            state["clone"] = True
        return len(toks) == 2
    base = _norm(toks[0]).rsplit("/", 1)[-1]
    if _PYTHONS.match(base):
        toks = toks[1:]
        return bool(toks) and _norm(toks[0]).rsplit("/", 1)[-1] in ("percolate-round.py", "percolate-round")
    if base in ("percolate-round.py", "percolate-round", "percolate-round.cmd"):
        return True
    if base != "git":
        return False
    rest = toks[1:]
    clone = state.get("clone", False)
    sibling = False
    while rest and rest[0] == "-C" and len(rest) > 1:
        clone = clone or bool(_PUBLISH_CLONE_RE.search(_norm(rest[1])))
        sibling = True
        rest = rest[2:]
    if not rest:
        return False
    if sibling and rest[0] in SIBLING_PROBE_GIT_VERBS:
        return not any(t.startswith("--output") for t in rest[1:])
    if rest[0] in PUBLISH_GIT_VERBS:
        return True
    return rest[0] in PUBLISH_CLONE_GIT_VERBS and clone


def publish_mechanics(command: object) -> bool:
    """True when every `&&`/`;`/newline segment of a Bash command is publish or build mechanics.

    Exempt: `git merge-tree|commit-tree|push|fetch`, `git checkout|switch|reset|clean` and `cd` only
    inside a publish clone (`scratch/*-pub`), `percolate-round.py`, and the read-only gate probes
    `git -C <dir> merge-base|log`. Trap: a pipe, redirect, backtick or nested substitution anywhere
    in a segment makes the command count, as does any other git verb, and a `git log`/`merge-base`
    without `-C` (diff, show, grep, bare log stay survey).
    """
    if not isinstance(command, str) or not command.strip():
        return False
    command = _OUTPUT_TAIL_RE.sub("", command)
    flat = _QUOTED_RE.sub("Q", command)
    if re.search(r"[|<>`]", flat):
        return False
    state: dict = {}
    segs = [s for s in re.split(r"&&|;|\n", command) if s.strip()]
    return bool(segs) and all(_segment_exempt(s, state) for s in segs)


_CROSS_READERS = ("grep", "rg", "cat", "head", "tail", "ls", "find", "wc", "jq")
_CROSS_GIT_READ_VERBS = ("log", "show", "grep", "ls-files", "merge-base", "rev-parse")
_CROSS_PATTERN_FIRST = ("grep", "rg")
_OUTSIDE_SCRIPT_EXT = (".py", ".sh", ".cmd", ".mjs")


def _outside(path: str, base: str, root: str) -> bool:
    p = os.path.expanduser(_norm(path))
    if not (os.path.isabs(p) or p.startswith("/")):
        p = os.path.join(base, p)
    np, r = os.path.normcase(os.path.normpath(p)), os.path.normcase(os.path.normpath(root))
    return not (np == r or np.startswith(r.rstrip(os.sep) + os.sep))


def cross_repo_work(command: object, repo_root: object = None) -> bool:
    """True for one plain Bash command that only reads outside the session repo root, lists releases, or runs an
    existing script outside it: an ops job across repos, not a survey of this repo.

    Exempt: `gh release list|view`; grep/rg/cat/head/tail/ls/find/wc/jq or `git -C <dir> log|show|grep|...` whose
    every path argument resolves outside the root (after an optional leading `cd <dir> &&`); `[python] <abs script>`
    outside the root. Trap: a chain, pipe, substitution or redirect counts, as does any path inside the root.
    """
    if not isinstance(command, str) or not command.strip():
        return False
    root = str(repo_root) if repo_root else request_cwd.current()
    base = root
    m = _LEAD_CD_RE.match(command)
    if m:
        target = _unquote(m.group(0).split()[1])
        command = command[m.end():]
        base = os.path.join(base, os.path.expanduser(_norm(target)))
    first, rest = _first_command_token(command)
    args = _plain_args(rest)
    if args is None or not first:
        return False
    name = _norm(first).rsplit("/", 1)[-1]
    if name == "gh":
        return args[:2] in (["release", "list"], ["release", "view"])
    if name == "git":
        if args[:1] != ["-C"] or len(args) < 3 or not _outside(args[1], base, root):
            return False
        return args[2] in _CROSS_GIT_READ_VERBS and not any(a.startswith("--output") for a in args[3:])
    if _PYTHONS.match(name) and args and not args[0].startswith("-"):
        first, args = args[0], args[1:]
        name = ""
    if not name or name not in _CROSS_READERS:
        script = _norm(first)
        return script.endswith(_OUTSIDE_SCRIPT_EXT) and (script.startswith("/") or script[1:2] == ":" or script[:1] == "~") and _outside(script, base, root)
    positional = [a for a in args if not a.startswith("-")]
    if name in _CROSS_PATTERN_FIRST:
        positional = positional[1:]
    return bool(positional) and all(_outside(a, base, root) for a in positional)


def is_test_run(command: object) -> bool:
    """True for one plain `pytest` / `python -m pytest` naming explicit test files, no chain."""
    if not isinstance(command, str) or _CHAIN_RE.search(command):
        return False
    toks = [_unquote(t) for t in command.split()]
    if toks and toks[0].startswith("cd "):
        return False
    if toks[:1] and _PYTHONS.match(_norm(toks[0]).rsplit("/", 1)[-1]):
        toks = toks[1:]
        if toks[:2] != ["-m", "pytest"]:
            return False
        toks = toks[2:]
    elif toks[:1] and _norm(toks[0]).rsplit("/", 1)[-1] == "pytest":
        toks = toks[1:]
    else:
        return False
    targets = [t for t in toks if not t.startswith("-")]
    return bool(targets) and all(re.search(r"(^|/)test_[^/]*\.py(::\S+)?$", t) for t in targets)


def classify(
    name: object,
    tool_input: object,
    opening: str,
    settings_home: Optional[str],
    test_used: bool = False,
    named: object = (),
    written: object = (),
    repo_root: object = None,
) -> tuple[bool, bool]:
    """(pre_counted, all_counted) for one main-thread tool call; `repo_root` defaults to the cwd.

    `pre_counted` applies the pre-fire exemptions (paths, settings-home CLI); `all_counted` keeps the
    path exemptions only, for the post-landing window, plus the publish-mechanics exemption and the
    window's one test run (`test_used` False).
    """
    if name not in COUNTED_TOOLS:
        return False, False
    inp = tool_input if isinstance(tool_input, dict) else {}
    if named_read(name, inp, named, written):
        return False, False
    if name == "Bash":
        cmd = inp.get("command")
        if memo_tooling(cmd) or lifecycle_op(cmd) or comms_integrity_write(cmd):
            return False, False
        if publish_mechanics(cmd) or cross_repo_work(cmd, repo_root):
            return False, False
        pre = not is_settings_bin_cli(cmd, settings_home)
        if not test_used and is_test_run(cmd):
            return pre, False
        return pre, True
    target = inp.get("file_path") if name == "Read" else inp.get("path")
    if path_exempt(target, opening):
        return False, False
    if isinstance(target, str) and isinstance(written, (list, tuple)) and any(_same_written(target, w) for w in written):
        return False, False
    return True, True


def run_footprint(repo_root, run_id: object) -> Optional[frozenset]:
    """Repo-relative paths of a run's write footprint from `state/warp/<run_id>/manifest.json`, else None.

    None (absent, unreadable or malformed manifest) means the footprint is unknown.
    Reads one file, spawns nothing.
    """
    if not isinstance(run_id, str) or not run_id or "/" in run_id or "\\" in run_id:
        return None
    try:
        man = json.loads(
            (Path(record_homes.record_path(str(repo_root), "warp", run_id)) / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(man, dict):
        return None
    found: set = set()
    for key in ("doc_writes", "review_declared_paths", "test_targets"):
        if isinstance(man.get(key), list):
            found.update(p for p in man[key] if isinstance(p, str))
    if isinstance(man.get("write_baseline"), dict):
        found.update(p for p in man["write_baseline"] if isinstance(p, str))
    for row in man.get("rows") or []:
        if isinstance(row, dict) and isinstance(row.get("writes"), list):
            found.update(p for p in row["writes"] if isinstance(p, str))
    return frozenset(re.sub(r"^(\./)+", "", _norm(p)) for p in found if p)


def _rel(token: str, repo_root) -> str:
    t = re.sub(r"^(\./)+", "", _norm(token.strip()))
    root = _norm(str(repo_root)).rstrip("/") + "/"
    return t[len(root):] if t.startswith(root) else t


def _path_hits_run(token: str, run_id: str, footprint: frozenset, repo_root) -> bool:
    rel = _rel(token, repo_root)
    if not rel:
        return False
    run_rel = _REL_WARP + "/" + run_id
    if rel.rstrip("/") == run_rel or rel.startswith(run_rel + "/"):
        return True
    suffix = run_id.rsplit("-", 1)[-1]
    base = rel.rsplit("/", 1)[-1]
    if (
        suffix
        and (rel.startswith("docs/plans/") or rel.startswith(_REL_SIZINGS + "/"))
        and re.search(r"-" + re.escape(suffix) + r"\.(md|ya?ml)$", base)
    ):
        return True
    if rel in footprint:
        return True
    prefix = "" if rel in (".", "") else rel.rstrip("/") + "/"
    return (rel == "." and bool(footprint)) or any(f.startswith(prefix) for f in footprint if prefix)


def touches_landed_run(name: object, tool_input: object, run_id: object, repo_root) -> bool:
    """True when a counted call reads, searches or tests the landed run's footprint or records.

    Records: `state/warp/<run_id>/`, plan and sizing files carrying the run's id suffix, and the
    delivery note (a manifest `doc_writes` path). An unknown footprint (no readable manifest) fails
    open: only the run's record dir and id-suffixed plan/sizing files count. Trap: a Bash command is
    scanned by word, so a chained command naming a footprint path anywhere counts.
    """
    if not isinstance(run_id, str) or not run_id:
        return False
    footprint = run_footprint(repo_root, run_id)
    known = footprint is not None
    footprint = frozenset(_norm(f) for f in footprint or ())
    inp = tool_input if isinstance(tool_input, dict) else {}
    cands: list = []
    if name == "Read":
        cands = [inp.get("file_path")]
    elif name in ("Grep", "Glob"):
        cands = [inp.get("path"), inp.get("glob")] + ([inp.get("pattern")] if name == "Glob" else [])
        if not inp.get("path"):
            cands.append(".")
    elif name == "Bash" and isinstance(inp.get("command"), str):
        words = re.split(r"[\s;&|<>()`\"']+", inp["command"])
        cands = [w for word in words for w in word.split("=")]
    else:
        return known
    return any(
        isinstance(c, str) and c and _path_hits_run(c, run_id, footprint, repo_root) for c in cands
    )


def _opening_text(content) -> str:
    if isinstance(content, str):
        return content[:OPENING_TEXT_CAP]
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(parts)[:OPENING_TEXT_CAP]


def _genuine_user(rec: dict):
    """The opening text of a user record that is not all tool_result, else None."""
    if rec.get("isMeta") is True:
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return None
    content = msg.get("content")
    if isinstance(content, list) and content and all(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    ):
        return None
    return _opening_text(content)


def _skill_disarms(inp: object) -> bool:
    name = inp.get("skill") if isinstance(inp, dict) else None
    if not isinstance(name, str):
        return False
    bare = name[len("coordinator:"):] if name.startswith("coordinator:") else name
    return bare in DISARM_SKILLS or is_engine_free_skill(name)


def _opening_disarms(rec: dict, opening: str) -> bool:
    """True when the PM record opening a window invokes an engine-free skill; harness blocks never do."""
    if rec.get("isCompactSummary") is True or is_harness_block(opening):
        return False
    return prompt_invokes_engine_free_skill(opening)


def _add(ids: list, tid: object) -> None:
    if isinstance(tid, str) and tid and tid not in ids:
        ids.append(tid)


def advance(
    transcript_path,
    state: dict,
    current_tool_use_id: Optional[str] = None,
    *,
    settings_home: Optional[str] = None,
    current_call: Optional[tuple] = None,
    repo_root: object = None,
) -> dict:
    """Fold transcript bytes appended since `state['offset']` into the window; returns a new state.

    `current_tool_use_id` joins the counted sets, classified from `current_call` (tool name, tool
    input) against the window's opening text as folded here, so the count holds whether or not the
    harness has written the current call's record. A trailing partial line is left for the next
    call. An unreadable transcript returns the state unchanged.
    """
    st = dict(state)
    for key in ("pre", "all", "asm", "named", "written"):
        st[key] = list(state.get(key) or [])
    st["landings"] = dict(state.get("landings") or {})
    try:
        with open(transcript_path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            offset = int(st.get("offset") or 0)
            if offset > size:
                offset = size
            if size - offset > READ_CAP:
                st["offset"] = size
                st["partial"] = True
                data = b""
            else:
                fh.seek(offset)
                data = fh.read(size - offset)
    except OSError:
        return st
    end = data.rfind(b"\n")
    if end >= 0:
        st["offset"] = offset + end + 1
        for line in data[:end].split(b"\n"):
            line = line.rstrip(b"\r")
            is_user = _USER_MARK in line
            is_tool = _ASSISTANT_MARK in line and _TOOL_USE_MARK in line
            if not (is_user or is_tool):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain") is True:
                continue
            if is_user:
                opening = _genuine_user(rec)
                if opening is not None:
                    st.update(
                        window=int(st.get("window") or 0) + 1,
                        opening=opening,
                        pre=[],
                        all=[],
                        fired=False,
                        disarmed=_opening_disarms(rec, opening),
                        revised=False,
                        test_used=False,
                        asm=[],
                        named=[],
                        written=[],
                    )
                else:
                    _fold_results(st, rec)
                continue
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                _fold_tool_use(st, block, settings_home, repo_root)
    if isinstance(current_tool_use_id, str) and current_tool_use_id:
        name, inp = current_call if current_call else (None, None)
        pre, every = classify(
            name, inp, st.get("opening") or "", settings_home, bool(st.get("test_used")), st.get("named"),
            st.get("written"), repo_root,
        )
        if pre:
            _add(st["pre"], current_tool_use_id)
        if every:
            _add(st["all"], current_tool_use_id)
    return st


def _fold_results(st: dict, rec: dict) -> None:
    """Record the paths an assembler's tool_result names; only results of assembler calls are read."""
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return
    asm = st.get("asm") or []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("tool_use_id") not in asm:
            continue
        body = block.get("content")
        if isinstance(body, list):
            body = "\n".join(b.get("text", "") for b in body if isinstance(b, dict) and isinstance(b.get("text"), str))
        for p in reply_paths(body):
            _add(st.setdefault("named", []), p)


def _task_key(name: str, inp: object) -> str:
    """Id (else subject) of the task a TaskUpdate / TodoWrite sets in_progress, else ''. TaskCreate never changes it."""
    if not isinstance(inp, dict):
        return ""
    if name == "TaskUpdate":
        items = [inp] if inp.get("status") == "in_progress" else []
    else:
        todos = inp.get("todos")
        items = [t for t in todos if isinstance(t, dict) and t.get("status") == "in_progress"] if isinstance(todos, list) else []
    for it in items[:1]:
        for field in ("taskId", "id", "subject", "content"):
            val = it.get(field)
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
                return str(val)
    return ""


def _fold_tool_use(st: dict, block: dict, settings_home: Optional[str], repo_root: object = None) -> None:
    name = block.get("name")
    inp = block.get("input")
    if name == "Workflow":
        if isinstance(inp, dict) and warp_fire.is_submit_name(inp.get("name")):
            st["fired"] = True
            st["test_used"] = False
            st["fire_seen"] = True
            st["fires"] = int(st.get("fires") or 0) + 1
        return
    if name == "Skill":
        if _skill_disarms(inp):
            st["disarmed"] = True
        return
    if name in _WRITE_TOOLS and isinstance(inp, dict):
        target = inp.get("file_path") or inp.get("notebook_path")
        if isinstance(target, str) and target and len(st.setdefault("written", [])) < WRITTEN_CAP:
            _add(st["written"], _norm(target))
        return
    if name in ("TaskUpdate", "TodoWrite"):
        key = _task_key(name, inp)
        if key and key != st.get("task_key"):
            st.update(pre=[], all=[], named=[], written=[], task_key=key)
        return
    pre, every = classify(
        name, inp, st.get("opening") or "", settings_home, bool(st.get("test_used")), st.get("named"),
        st.get("written"), repo_root,
    )
    if name == "Bash" and isinstance(inp, dict):
        op = lifecycle_op(inp.get("command"))
        if op == "workflow.revise":
            st["revised"] = True
        elif op and op.endswith("-assemble"):
            _add(st.setdefault("asm", []), block.get("id"))
        elif not st.get("test_used") and is_test_run(inp.get("command")):
            st["test_used"] = True
    if pre:
        _add(st["pre"], block.get("id"))
    if every:
        _add(st["all"], block.get("id"))


__all__ = [
    "COUNTED_TOOLS",
    "DISARM_SKILLS",
    "advance",
    "classify",
    "fresh_state",
    "is_settings_bin_cli",
    "is_test_run",
    "publish_mechanics",
    "run_footprint",
    "touches_landed_run",
    "lifecycle_op",
    "load_state",
    "path_exempt",
    "save_state",
    "state_path",
]
