"""coordinator_core.bash_guards.guard_headless_claude_plugin_dir --
``check_headless_claude_plugin_dir``: a headless ``claude -p`` / ``--print`` /
``--bg`` launch that carries no ``--plugin-dir`` is rewritten to load the resolved
coordinator plugin root and the hooks module beside it; an unresolvable root allows with an advisory. Dev
install only: without the sentinel the guard is a no-op.

Command words are located by a quote-aware scan of the raw text (segments split
on unquoted ``;``, ``&``, ``|``, newline), so ``claude`` inside a quoted string
or as an argument never matches, and the insertion point is a byte offset in
the original command. Pure string work plus the in-process resolver -- no spawn.
"""

from __future__ import annotations

import shlex
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling,
    token_matches_binary,
)
from coordinator_core.bash_guards._dc_shell_text import (
    _HEREDOC_INTRO_RE,
    _strip_heredoc_bodies,
)
from coordinator_core.bash_guards._rewrite_support import (
    _advisory_record,
    _allow_rewrite_record,
    _bt_peel_wrapper_prefix,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "advisory"
MATCHERS = COMMAND_TOOL_NAMES

_GUARD_NAME = "headless-claude-plugin-dir"

_SEPARATORS = ";&|\n"
_Word = Tuple[int, int, str]
_HEADLESS_FLAGS = ("-p", "--print", "--bg")


def _blank_heredoc_bodies(cmd: str) -> str:
    """``cmd`` with heredoc body lines spaced out, so byte offsets stay valid.

    The shared ``_strip_heredoc_bodies`` decides whether any body exists (it
    leaves an unterminated heredoc alone); this only keeps the offsets."""
    if _strip_heredoc_bodies(cmd) == cmd:
        return cmd
    out: List[str] = []
    word: Optional[str] = None
    strip_tabs = False
    for line in cmd.split("\n"):
        if word is None:
            out.append(line)
            m = _HEREDOC_INTRO_RE.search(line)
            if m:
                seg = m.group(0)
                strip_tabs = len(seg) > 2 and seg[2] == "-"
                word = seg[3:] if strip_tabs else seg[2:]
                if word and word[0] in ("'", '"'):
                    word = word[1:-1]
            continue
        if (line.lstrip("\t") if strip_tabs else line) == word:
            word = None
        out.append(" " * len(line))
    return "\n".join(out)


def _scan_segments(cmd: str) -> List[List[_Word]]:
    """Split `cmd` into segments of raw words: ``(start, end, raw_text)``."""
    segments: List[List[_Word]] = []
    words: List[_Word] = []
    n = len(cmd)
    i = 0
    start = -1
    quote = ""

    def close(end: int) -> None:
        nonlocal start
        if start >= 0:
            words.append((start, end, cmd[start:end]))
            start = -1

    while i < n:
        ch = cmd[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
            i += 1
            continue
        if ch in "'\"":
            if start < 0:
                start = i
            quote = ch
        elif ch == "\\" and i + 1 < n and cmd[i + 1] != "\n":
            if start < 0:
                start = i
            i += 1
        elif ch in _SEPARATORS:
            close(i)
            if words:
                segments.append(words)
                words = []
        elif ch in " \t\r":
            close(i)
        elif start < 0:
            start = i
        i += 1
    if quote:
        return []
    close(n)
    if words:
        segments.append(words)
    return segments


def _plain(raw: str) -> str:
    if "'" not in raw and '"' not in raw:
        return raw
    if exceeds_tokenizable_ceiling(raw):
        return raw
    try:
        parts = shlex.split(raw)
    except ValueError:
        return raw
    return parts[0] if len(parts) == 1 else raw


def _launch_index(words: List[_Word]) -> Optional[int]:
    """Index of the `claude` command word in a segment, or None."""
    plain = [_plain(w[2]) for w in words]
    peeled = _bt_peel_wrapper_prefix(plain)
    idx = len(plain) - len(peeled)
    if idx < len(plain) and token_matches_binary(plain[idx], "claude"):
        return idx
    return None


def _is_dev_install() -> bool:
    """True only where a registered repo carries the `.coordinator-dev-repo` sentinel."""
    try:
        from coordinator_core._fleet_names import doctrine_repo_name

        return doctrine_repo_name() is not None
    except Exception:
        return False


def _plugin_root() -> Optional[str]:
    try:
        from coordinator_core.claude_plugin_flags import registered_coordinator_dir

        return registered_coordinator_dir()
    except Exception:
        return None


def check_headless_claude_plugin_dir(
    cmd: str, session_id: str = "", payload: Optional[Dict[str, Any]] = None
) -> Any:
    if not cmd or "claude" not in cmd.lower():
        return None
    inserts: List[int] = []
    for words in _scan_segments(_blank_heredoc_bodies(cmd)):
        idx = _launch_index(words)
        if idx is None:
            continue
        args = [_plain(w[2]) for w in words[idx + 1:]]
        if not any(a in _HEADLESS_FLAGS for a in args):
            continue
        # `--bare` asks for no plugins by definition; adding one defeats a deliberate clean run.
        if any(a == "--bare" or a == "--plugin-dir" or a.startswith("--plugin-dir=") for a in args):
            continue
        inserts.append(words[idx][1])
    if not inserts:
        return None
    if not _is_dev_install():
        return None
    root = _plugin_root()
    if not root:
        from coordinator_core.guard_messages.alternative_record import AdaptableOffer

        return _advisory_record(
            _GUARD_NAME,
            "Coordinator plugin not found; this headless `claude` launch runs with "
            "no coordinator skills or agents.",
            (AdaptableOffer(template="claude-author", what_to_adapt="the launch arguments"),),
            em_text=(
                "Coordinator plugin not found; this headless `claude` launch runs with "
                "no coordinator skills or agents. Launch via `claude-author`."
            ),
        )
    from coordinator_core.claude_plugin_flags import plugin_dir_flags

    flag = "".join(" " + shlex.quote(word.replace("\\", "/")) for word in plugin_dir_flags(root))
    new_cmd = cmd
    for pos in reversed(inserts):
        new_cmd = new_cmd[:pos] + flag + new_cmd[pos:]
    note = "Headless `claude` launch rewritten to add%s." % flag
    return _allow_rewrite_record(_GUARD_NAME, new_cmd, note, em_text=note)
