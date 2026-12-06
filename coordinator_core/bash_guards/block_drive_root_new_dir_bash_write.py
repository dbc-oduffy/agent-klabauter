"""coordinator_core.bash_guards.block_drive_root_new_dir_bash_write -- hard-deny guard for the
Bash and PowerShell surfaces against a command that CREATES a new top-level entry on a drive
root or directly below the home dir.

Targets come from the parse-only sink extractors plus a local supplement (PowerShell
``mkdir``/``md``/``ni``, ``New-Item -Path/-Name``, and the ``-o``/``--out`` family for absolute
values only) and values assigned to TMP/TEMP/TMPDIR/PYTEST_DEBUG_TEMPROOT in either dialect; the
predicate and deny text live in ``write_guards._drive_root``. A single regex lifts path-shaped
candidates ahead of tokenising and one ``lexists`` per candidate decides whether
the command can create anything new at all; only then is it tokenised. The pre-pass never denies
by itself. Spawns no process. Never fails closed. A shell-parsed target set cannot see writes made
inside a script, an interpreter body or ``xargs``: a speedbump, the Stop-time leg stays
the backstop.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

from coordinator_core.bash_guards._command_tokenizer import (
    ResolutionConfidence,
    normalize_executable_basename,
    resolve_command_positions,
)
from coordinator_core.bash_guards._dialect import (
    Dialect,
    dialect_from_tool_name,
    resolve_segments_for_dialect,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    _host_is_windows,
    _native_path,
    extract_write_sink_targets_for_segment,
    extract_write_sink_targets_powershell,
    resolve_relative,
    translate_msys_path,
)
from coordinator_core.bash_guards.block_home_root_bash_write import _expand_home_var
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.write_guards._drive_root import (
    configured_drive_roots,
    deny_reason,
    is_subagent_payload,
    new_top_level_entry,
    override_active,
)
from coordinator_core.write_guards._home_root import home_roots

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 63

_HOME_VAR = r"\$\{?HOME\}?|\$env:HOME|\$\{?USERPROFILE\}?|\$env:USERPROFILE|%USERPROFILE%"

# Path-shaped runs: drive-absolute, leading-slash (incl. MSYS) and home-spelled.
_CAND_RE = re.compile(
    r"(?:(?<![\w])[A-Za-z]:[\\/]|(?<![^\s'\"=>])(?:/|~|" + _HOME_VAR + r"))[^\s'\"`;|&<>()]*",
    re.IGNORECASE,
)
_ROOT_SPELLING_RE = re.compile(r"^(?:[A-Za-z]:|/[A-Za-z]?|~|" + _HOME_VAR + r")$", re.IGNORECASE)
_ABSOLUTE_VALUE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/|~|\$|%USERPROFILE%)", re.IGNORECASE)

# Git Bash maps these into its own install root, not a drive root.
_MSYS_MOUNT_RE = re.compile(
    r"^/(?:tmp|usr|etc|bin|dev|proc|opt|var|mingw32|mingw64|ucrt64|clang64|cygdrive)(?:/|$)"
)

_OUT_FLAGS = frozenset({"-o", "--out", "--output", "--outdir", "--out-dir", "--output-dir", "--basetemp"})
_CLIMB_RE = re.compile(r"(?:^|[\s='\"/\\])\.\.(?:[/\\'\"\s]|$)")
_OUT_FLAG_RE = re.compile(r"(?<![\w-])(?:-o|" + "|".join(re.escape(f) for f in sorted(_OUT_FLAGS - {"-o"})) + r")(?=[\s=]|$)")
_PS_DIR_HEADS =frozenset({"new-item", "ni", "mkdir", "md"})


def _env(payload: Dict[str, Any]) -> Optional[Mapping[str, str]]:
    env = payload.get("env")
    return env if isinstance(env, dict) else None


def _is_root_dir(path: str, env: Optional[Mapping[str, str]]) -> bool:
    nt = _native_path()
    native = translate_msys_path(path)
    if native is None:
        return False
    norm = nt.normpath(native)
    if nt.isabs(norm) and nt.dirname(norm) == norm:
        return True
    key = nt.normcase(norm)
    return key in home_roots(env) or any(
        nt.normcase(nt.normpath(r)) == key for r in configured_drive_roots(env)
    )


def _is_root_spelling(cand: str, env: Optional[Mapping[str, str]]) -> bool:
    stripped = cand.rstrip("/\\")
    if not stripped:
        return True
    if _ROOT_SPELLING_RE.match(stripped):
        return True
    return _is_root_dir(_expand_home_var(cand, None), env)


def _judge(raw: str, cwd: Optional[str], dialect: Optional[Dialect], env: Optional[Mapping[str, str]]) -> Optional[str]:
    target = _expand_home_var(raw, dialect)
    bare = not (dialect is not Dialect.POWERSHELL and _MSYS_MOUNT_RE.match(target))
    return new_top_level_entry(target, cwd, bare_slash_is_drive_root=bare, env=env)


_ENV_VALUE = r"""("[^"]*"|'[^']*'|[^\s;&|()'"]+)"""
_TEMP_VARS = r"(?:TMP|TEMP|TMPDIR|PYTEST_DEBUG_TEMPROOT)"
# Bash `[export|env] TMP=v` (the tokenizer peels inline assignments, so this reads the text) and
# the PowerShell `$env:TMP = v`, `Set-Item env:TMP v`, `SetEnvironmentVariable('TMP','v')` shapes.
_TEMP_ENV_RES = (
    re.compile(r"(?<![\w$:.\-/\\])" + _TEMP_VARS + r"=" + _ENV_VALUE, re.IGNORECASE),
    re.compile(r"\$\{?env:" + _TEMP_VARS + r"\}?\s*=\s*" + _ENV_VALUE, re.IGNORECASE),
    re.compile(
        r"(?<![\w-])(?:set-item|si|set-content|sc|new-item|ni)\s+(?:-path\s+)?env:" + _TEMP_VARS
        + r"\s+(?:-value\s+)?" + _ENV_VALUE,
        re.IGNORECASE,
    ),
    re.compile(r"SetEnvironmentVariable\(\s*['\"]" + _TEMP_VARS + r"['\"]\s*,\s*" + _ENV_VALUE, re.IGNORECASE),
)


_PRINT_HEAD_RE = re.compile(r"^\s*(?:echo|printf|write-host|write-output)\b", re.IGNORECASE)
_SEGMENT_SPLIT_RE = re.compile(r"[;&|\n]")


def _in_printed_text(cmd: str, pos: int) -> bool:
    """True when `pos` sits inside a quote opened by an echo/printf-style segment: text, not an assignment."""
    segment = _SEGMENT_SPLIT_RE.split(cmd[:pos])[-1]
    return bool(_PRINT_HEAD_RE.match(segment)) and (segment.count('"') % 2 == 1 or segment.count("'") % 2 == 1)


def _temp_env_values(cmd: str) -> Iterable[str]:
    """Values assigned to TMP/TEMP/TMPDIR that are absolute, home-spelled or `..`-climbing."""
    for pattern in _TEMP_ENV_RES:
        for m in pattern.finditer(cmd):
            if _in_printed_text(cmd, m.start()):
                continue
            value = m.group(1).strip("\"'")
            if _is_judgeable(value):
                yield value


def _has_temp_env(cmd: str) -> bool:
    return any(p.search(cmd) for p in _TEMP_ENV_RES)


def _is_judgeable(value: str) -> bool:
    return bool(_ABSOLUTE_VALUE_RE.match(value) or ".." in value.replace("\\", "/").split("/"))


def _bash_targets(cmd: str) -> Iterable[str]:
    for rc in resolve_command_positions(cmd, preserve_windows_backslashes=_host_is_windows()):
        if rc.confidence == ResolutionConfidence.UNRESOLVED or not rc.tokens:
            continue
        tokens = rc.tokens
        yield from extract_write_sink_targets_for_segment(tokens, normalize_executable_basename(tokens[0]))
        yield from _out_flag_values(tokens)
    yield from _temp_env_values(cmd)


def _powershell_targets(cmd: str) -> Iterable[str]:
    segments = resolve_segments_for_dialect(cmd, Dialect.POWERSHELL, guard_name="block-drive-root-new-dir-bash-write")
    for tokens, _pipe in segments or ():
        if not tokens:
            continue
        head = tokens[0].lower()
        yield from extract_write_sink_targets_powershell(tokens, head)
        if head in _PS_DIR_HEADS:
            yield from _ps_dir_target(tokens[1:])
        yield from _out_flag_values(tokens)
    yield from _ps_out_eq_values(cmd)
    yield from _temp_env_values(cmd)


_SEARCH_HEADS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack"})


def _is_search_command(tokens: List[str]) -> bool:
    """`grep`/`rg`/`git grep`: their `-o` is only-matching, a boolean, and the next word a pattern.
    `git` counts when `grep` is among its first three args (`git -C dir grep`)."""
    head = normalize_executable_basename(tokens[0])
    return head in _SEARCH_HEADS or (head == "git" and "grep" in tokens[1:4])


def _out_flag_values(tokens: List[str]) -> Iterable[str]:
    """Values of `-o`/`--out`/`--basetemp` style flags, when absolute, home-spelled or `..`-climbing."""
    only_matching = _is_search_command(tokens)
    for i, tok in enumerate(tokens):
        if only_matching and tok == "-o":
            continue
        flag, eq, value = tok.partition("=")
        if eq and flag in _OUT_FLAGS:
            pass
        elif tok in _OUT_FLAGS and i + 1 < len(tokens):
            value = tokens[i + 1]
        else:
            continue
        value = value.strip("\"'")
        if _is_judgeable(value):
            yield value


_OUT_EQ_RE = re.compile(
    r"(?<![\w-])(?:" + "|".join(re.escape(f) for f in sorted(_OUT_FLAGS - {"-o"})) + r")=" + _ENV_VALUE,
)


def _ps_out_eq_values(cmd: str) -> Iterable[str]:
    """`--basetemp=<drive>:\\x`: the PowerShell tokenizer splits at the drive colon, so read the text."""
    for m in _OUT_EQ_RE.finditer(cmd):
        value = m.group(1).strip("\"'")
        if _is_judgeable(value):
            yield value


def _ps_dir_target(args: List[str]) -> Iterable[str]:
    """`mkdir`/`md`/`ni`/`New-Item` path, with `-Name` joined onto `-Path`."""
    path = name = None
    positional: List[str] = []
    skip = False
    for i, tok in enumerate(args):
        if skip:
            skip = False
            continue
        low = tok.lower()
        if low.startswith("-"):
            has_value = i + 1 < len(args)
            if low.startswith("-pa") and has_value:
                path, skip = args[i + 1], True
            elif low.startswith("-na") and has_value:
                name, skip = args[i + 1], True
            elif low.startswith(("-it", "-va", "-ty")) and has_value:
                skip = True
        else:
            positional.append(tok)
    if path is None and positional:
        path = positional[0]
    path = (path or "").strip("\"'")
    if name:
        yield (path + "/" + name.strip("\"'")) if path else name.strip("\"'")
    elif path:
        yield path


def _cwd_is_root(cwd: Optional[str], env: Optional[Mapping[str, str]]) -> bool:
    return bool(cwd) and _is_root_dir(cwd, env)


def _can_create_new(cmd: str, cwd: Optional[str], dialect: Optional[Dialect], env: Optional[Mapping[str, str]]) -> bool:
    """Existence pre-pass: False only when no candidate can be new and nothing is root-relative."""
    if _cwd_is_root(cwd, env) or (_CLIMB_RE.search(cmd) and (_OUT_FLAG_RE.search(cmd) or _has_temp_env(cmd))):
        return True
    for cand in _CAND_RE.findall(cmd):
        if _is_root_spelling(cand, env) or _judge(cand, cwd, dialect, env):
            return True
    return False


def _new_entry(cmd: str, cwd: Optional[str], dialect: Optional[Dialect], env: Optional[Mapping[str, str]]) -> Optional[str]:
    targets = _powershell_targets(cmd) if dialect is Dialect.POWERSHELL else _bash_targets(cmd)
    for raw in targets:
        name = _judge(raw, cwd, dialect, env)
        if name:
            return name
    return None


_INTERPRETER_RE = re.compile(
    r"(?<![\w./\\-])(?:python(?:3(?:\.\d+)?)?|py|pythonw|node|nodejs|deno|bun|ruby|perl)(?:\.exe)?(?=[\s;&|]|$)",
    re.IGNORECASE,
)
_LEADING_CD_RE = re.compile(r"""\s*cd\s+(?:/d\s+)?("[^"]+"|'[^']+'|[^\s;&|]+)\s*(?:&&|;)""")
_MSYS_DRIVE_CAND_RE = re.compile(r"^/[A-Za-z](?:/|$)")


def _effective_cwd(cmd: str, cwd: Optional[str]) -> Optional[str]:
    """`cwd` after the leading `cd <dir> &&` chain: `cd /tmp && cd / && w` writes under `/`."""
    pos = 0
    while True:
        m = _LEADING_CD_RE.match(cmd, pos)
        if not m:
            return cwd
        cwd = resolve_relative(cwd or "", m.group(1).strip("\"'")) or cwd
        pos = m.end()


def _invoked_heads(cmd: str) -> frozenset:
    """Shell-level command words (`/c/.../tool.exe args`): executed, never write targets.

    Trap: matching is by literal string, so an interpreter that also writes the same literal
    it invokes is exempt from the MSYS reading."""
    heads = set()
    for rc in resolve_command_positions(cmd, preserve_windows_backslashes=_host_is_windows()):
        if rc.confidence != ResolutionConfidence.UNRESOLVED and rc.tokens:
            heads.add(rc.tokens[0].strip("\"'"))
    return frozenset(heads)


_DELETE_CMD_RE = re.compile(r"(?<![\w./\\-])(?:rm|rmdir|rd|del|erase|ri|remove-item)(?:\.exe)?\s", re.IGNORECASE)
_DELETE_CALL_RE = re.compile(r"(?:rmtree|unlink|rmdir|removedirs|remove)\(\s*[rbuf]{0,2}['\"]$", re.IGNORECASE)


def _is_delete_operand(prefix: str) -> bool:
    """True when the literal that follows `prefix` is a delete's operand: a delete removes, never creates."""
    return bool(_DELETE_CALL_RE.search(prefix) or _DELETE_CMD_RE.search(re.split(r"[;&|\n]", prefix)[-1]))


def _quoted_word(cmd: str, m: "re.Match[str]") -> str:
    """The candidate widened to its closing quote when a quote opens right before it and
    whitespace ends the match: a quoted path with spaces is one word."""
    start, end = m.start(), m.end()
    if start == 0 or cmd[start - 1] not in "\"'" or end >= len(cmd) or cmd[end] not in " \t":
        return m.group(0)
    close = cmd.find(cmd[start - 1], end)
    if close == -1 or "\n" in cmd[end:close]:
        return m.group(0)
    return cmd[start:close]


def _interpreter_new_entry(cmd: str, cwd: Optional[str], env: Optional[Mapping[str, str]]) -> Optional[str]:
    """Both readings of each `/x/...` literal (MSYS and cwd-drive) when a native interpreter runs."""
    if not _host_is_windows() or not _INTERPRETER_RE.search(cmd):
        return None
    eff = _effective_cwd(cmd, cwd)
    invoked = _invoked_heads(cmd)
    for m in _CAND_RE.finditer(cmd):
        cand = _quoted_word(cmd, m)
        if _MSYS_DRIVE_CAND_RE.match(cand) and cand not in invoked and not _is_delete_operand(cmd[: m.start()]):
            name = new_top_level_entry(cand, eff, env=env, interpreter=True)
            if name:
                return name
    return None


_HEREDOC_RE = re.compile(r"(?<!<)<<-?[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([A-Za-z_][\w]*))[^\n]*\n")


def _strip_heredoc_bodies(cmd: str) -> str:
    """`cmd` with each heredoc body removed: body text is prose or script, never a shell target."""
    out: List[str] = []
    pos = 0
    while True:
        m = _HEREDOC_RE.search(cmd, pos)
        if not m:
            out.append(cmd[pos:])
            return "".join(out)
        tag = m.group(1) or m.group(2) or m.group(3)
        out.append(cmd[pos : m.end()])
        end = re.search(r"^[ \t]*" + re.escape(tag) + r"[ \t]*$", cmd[m.end() :], re.MULTILINE)
        if not end:
            return "".join(out)
        pos = m.end() + end.start()


def _warn(name: str) -> Any:
    """Advisory for an uncertain parse: allow plus a suggestion, never a deny."""
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, AlternativeRecord

    text = (
        "Advisory: the command text names a new top-level entry '%s' on a drive root or home, but the "
        "write is inside an interpreter body, so it is not certain. If it creates it, write under "
        "<repo>/scratch/ instead." % name
    )
    return AlternativeRecord(
        verdict_kind="advisory",
        guard_name="block-drive-root-new-dir-bash-write",
        summary=text,
        members=(AdaptableOffer(template="write under <repo>/scratch/", what_to_adapt="<repo>"),),
    )


def _deny(name: str) -> Any:
    """The deny record; a non-strict guard level returns the leveled envelope instead."""
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, AlternativeRecord, Audience
    from coordinator_core.guard_messages.render import render

    legacy = deny_reason(name)
    summary, _, offer = legacy.partition(" Instead: ")
    record = AlternativeRecord(
        verdict_kind="deny",
        guard_name="block-drive-root-new-dir-bash-write",
        summary=summary,
        em_text=legacy,
        members=(AdaptableOffer(template=offer or "write under <repo>/scratch/", what_to_adapt="<repo>"),),
    )
    envelope = render(record, Audience.EM)
    leveled = apply_guard_level("block-drive-root-new-dir-bash-write", envelope)
    return record if leveled == envelope else leveled


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        tool_name = payload.get("tool_name") or ""
        if tool_name not in MATCHERS:
            return None
        tool_input = payload.get("tool_input") or {}
        cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
        if not cmd or not is_subagent_payload(payload) or override_active(payload):
            return None
        cwd = payload.get("cwd")
        env = _env(payload)
        dialect = dialect_from_tool_name(tool_name)
        cmd = cmd.replace("\r", "")
        name = _interpreter_new_entry(cmd, cwd, env)
        if name:
            return _warn(name)
        cmd = _strip_heredoc_bodies(cmd)
        cwd = _effective_cwd(cmd, cwd)
        if not _can_create_new(cmd, cwd, dialect, env):
            return None
        name = _new_entry(cmd, cwd, dialect, env)
        return _deny(name) if name else None
    except Exception:
        return None
