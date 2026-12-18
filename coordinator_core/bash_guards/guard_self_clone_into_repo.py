"""coordinator_core.bash_guards.guard_self_clone_into_repo -- PreToolUse(Bash,
PowerShell) hard-deny for a `git clone` whose destination lies inside a git work tree.

Denied, PROVEN destinations only: `git clone <src> [<dest>]` (also `git -C <dir> clone`, inside
`bash -c`/`pwsh -Command` bodies, after a `cd`) whose resolved destination has an ancestor holding
`.git`. The destination may be omitted (derived from the source basename).
Allowed: a destination under `paths.scratch_root` or `~/.coordinator-temp`, one under the resolving
repo's own `scratch/`, a destination outside any work tree, and any destination holding an
unresolved variable, glob or substitution.
Denied even outside a work tree: a destination under `<system temp>/claude` (a session scratchpad).
Spawns no process. Never fails closed.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, Optional

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 66

TRIPWIRE = "A-GIT-CLONE-INTO-A-REPO-TREE-IS-REFUSED"
SCRATCHPAD_TRIPWIRE = "A-CLONE-INTO-A-SESSION-SCRATCHPAD-IS-REFUSED"
_SCRATCHPAD = "<session scratchpad>"
_WIN = sys.platform == "win32"
_SEGMENT_BREAKS = "\n;|(){}&"
_SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell"}
_WRAPPERS = {"command", "builtin", "exec", "sudo", "nohup", "time", "env", "nice", "setsid", "timeout",
             "!", "then", "do", "else", "if", "while", "until"}
_MAX_DEPTH = 2
_OPEN, _CLOSE = "\x00(", "\x00)"
_DYNAMIC = re.compile(r"[$`*?\[\]%{}()]")
_CLONE_VALUE_OPTS = {
    "-b", "--branch", "--depth", "-o", "--origin", "--reference", "--reference-if-able", "-c", "--config",
    "--separate-git-dir", "--template", "-j", "--jobs", "--filter", "-u", "--upload-pack",
    "--server-option", "--shallow-since", "--shallow-exclude", "--bundle-uri", "--revision",
    "--recurse-submodules-default",
}
_GIT_VALUE_OPTS = {"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix",
                   "--config-env"}


def _split(text: str) -> list[list[str]]:
    """Segments of tokens: quotes stripped, heredoc bodies dropped, no backslash escapes (Windows paths).

    A bare `(` or `)` is its own one-token marker segment so a subshell's `cd` can be scoped.
    """
    out: list[str] = []
    end = None
    for line in text.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m and "<<<" not in line:
            end = m.group(1)
    text = "\n".join(out)
    segs: list[list[str]] = []
    toks: list[str] = []
    cur: list[str] = []
    in_tok = False
    quote = ""
    opens: list[bool] = []

    def end_tok() -> None:
        nonlocal cur, in_tok
        if in_tok:
            toks.append("".join(cur))
        cur, in_tok = [], False

    def end_seg() -> None:
        nonlocal toks
        end_tok()
        if toks:
            segs.append(toks)
        toks = []

    for c in text:
        if quote:
            if c == quote:
                quote = ""
            else:
                cur.append(c)
        elif c in "'\"":
            quote, in_tok = c, True
        elif c in " \t\r":
            end_tok()
        elif c in _SEGMENT_BREAKS:
            if c == ")" and opens:
                bare = opens.pop()
                if bare:
                    end_seg()
                    segs.append([_CLOSE])
                else:
                    cur.append(c)
            elif c in "(){}" and in_tok:
                if c == "(":
                    opens.append(False)
                cur.append(c)
            else:
                end_seg()
                if c == "(":
                    opens.append(True)
                    segs.append([_OPEN])
        else:
            cur.append(c)
            in_tok = True
    end_seg()
    return segs


def _msys(p: str) -> str:
    if _WIN:
        m = re.match(r"^/(?:cygdrive/)?([A-Za-z])(/.*)?$", p)
        if m:
            return f"{m.group(1)}:{m.group(2) or '/'}"
    return p


def _expand_home(p: str) -> str | None:
    """`p` with a leading `~` or home variable expanded; None when the rest is dynamic."""
    m = re.match(r"^(?:~|\$\{?HOME\}?|\$\{?USERPROFILE\}?|\$\{?env:(?:USERPROFILE|HOME)\}?|%USERPROFILE%)(?=[\\/]|$)",
                 p, re.IGNORECASE)
    rest = p[m.end():] if m else p
    if _DYNAMIC.search(rest) or (not m and p.startswith("~")):
        return None
    return os.path.expanduser("~") + rest if m else p


def _resolve(raw: str, base: str | None) -> str | None:
    """Absolute normalized path for `raw` against `base`; None when it cannot be proven."""
    exp = _expand_home(raw)
    if exp is None or not exp:
        return None
    exp = _msys(exp.replace("\\", "/"))
    if not (exp.startswith("/") or re.match(r"^[A-Za-z]:/", exp)):
        if base is None:
            return None
        exp = base + "/" + exp
    return os.path.normpath(exp)


def _key(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _within(path: str, root: str) -> bool:
    p, r = _key(path), _key(root)
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


def _head(tokens: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
        elif t in _WRAPPERS:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-") and len(tokens[i]) > 1:
                i += 1
        else:
            break
    if i >= len(tokens):
        return "", []
    name = re.split(r"[\\/]", tokens[i])[-1].lower()
    return (name[:-4] if name.endswith(".exe") else name), tokens[i + 1:]


def _clone_dest(args: list[str], base: str | None) -> tuple[str, str | None] | None:
    """(raw destination, base it resolves against) when `args` is a `git ... clone` invocation, else None."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            nxt = _resolve(args[i + 1], base)
            base = nxt
            i += 2
        elif a in _GIT_VALUE_OPTS:
            i += 2
        else:
            i += 1
    if i >= len(args) or args[i] != "clone":
        return None
    rest = args[i + 1:]
    pos: list[str] = []
    k = 0
    while k < len(rest):
        a = rest[k]
        if a == "--":
            pos += rest[k + 1:]
            break
        if a.startswith("-") and len(a) > 1:
            k += 2 if a in _CLONE_VALUE_OPTS else 1
        else:
            pos.append(a)
            k += 1
    if not pos:
        return None
    if len(pos) >= 2:
        return pos[1], base
    src = pos[0].rstrip("/\\")
    leaf = re.split(r"[\\/:]", src)[-1]
    leaf = leaf[:-4] if leaf.endswith(".git") else leaf
    return (leaf, base) if leaf and leaf not in (".", "..") else None


def _scratch_root() -> str | None:
    """`paths.scratch_root` from the machine registry when set and an existing directory; None otherwise."""
    try:
        from coordinator_core import machine_resolver

        raw = machine_resolver.registry_get("paths.scratch_root")
        if not raw or not str(raw).strip():
            return None
        root = os.path.expanduser(str(raw).strip())
        return root if os.path.isdir(root) else None
    except (Exception, SystemExit):  # noqa: BLE001 -- an unreadable registry withholds the exemption
        return None


def _work_tree_of(dest: str) -> str | None:
    """Nearest ancestor of `dest` holding `.git` (dir or file); None when there is none."""
    cur = os.path.dirname(dest)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _in_session_scratchpads(dest: str) -> bool:
    """True when `dest` lies under `<system temp>/claude`, the root of every session scratchpad."""
    try:
        import tempfile

        temp = tempfile.gettempdir()
        roots = {os.path.join(temp, "claude"), os.path.join(os.path.realpath(temp), "claude")}
    except Exception:
        return False
    return any(_within(dest, r) for r in roots)


def _refusal(dest: str) -> str | None:
    """The work tree `dest` would land inside, unless an allowed location; None to allow."""
    home = os.path.expanduser("~")
    if _within(dest, os.path.join(home, ".coordinator-temp")):
        return None
    root = _scratch_root()
    if root and _within(dest, root):
        return None
    if _in_session_scratchpads(dest):
        return _SCRATCHPAD
    tree = _work_tree_of(dest)
    if tree is None:
        return None
    if _within(dest, os.path.join(tree, "scratch")):
        return None
    return tree


def _scan(command: str, cwd: str | None, depth: int = 0) -> tuple[str, str] | None:
    base = os.path.normpath(_msys(cwd.replace("\\", "/"))) if cwd else None
    saved: list[str | None] = []
    for tokens in _split(command):
        if tokens[0] == _OPEN:
            saved.append(base)
            continue
        if tokens[0] == _CLOSE:
            base = saved.pop() if saved else base
            continue
        name, args = _head(tokens)
        if not name:
            continue
        if name in ("cd", "pushd", "chdir", "set-location", "sl") and args:
            rest = [a for a in args if not a.startswith("-")]
            base = _resolve(rest[0], base) if rest else base
            continue
        if name in _SHELLS and depth < _MAX_DEPTH:
            for k, t in enumerate(args[:-1]):
                if re.match(r"^-[A-Za-z]*c$", t) or t.lower() in ("-command", "-c"):
                    hit = _scan(args[k + 1], base, depth + 1)
                    if hit:
                        return hit
            continue
        if name != "git":
            continue
        parsed = _clone_dest(args, base)
        if parsed is None:
            continue
        raw, dest_base = parsed
        dest = _resolve(raw, dest_base)
        if dest is None:
            continue
        tree = _refusal(dest)
        if tree:
            return dest, tree
    return None


def _deny_reason(dest: str, tree: str) -> str:
    if tree == _SCRATCHPAD:
        return (
            f"[guard] {SCRATCHPAD_TRIPWIRE}: `git clone` into {dest[:160]} lands in a session scratchpad "
            "(`<system temp>/claude/...`), which is never pruned per clone and fills the disk with full "
            "checkouts. Clone under `<scratch_root>/<repo>/...` (`scratch_dir(repo, tool, run_id)` in "
            "`_scratch_root.py`; `machine-local get paths.scratch_root`), or `~/.coordinator-temp/`; "
            f"its maker deletes it after use. Tripwire: {SCRATCHPAD_TRIPWIRE}."
        )
    return (
        f"[guard] {TRIPWIRE}: `git clone` into {dest[:160]} lands inside the work tree {tree[:160]}; a "
        "clone left in a repo tree is litter nothing owns. Clone under "
        "`<scratch_root>/<repo>/...` (`scratch_dir(repo, tool, run_id)` in `_scratch_root.py`; "
        "`machine-local get paths.scratch_root`), or `~/.coordinator-temp/` (auto-pruned after 24h); "
        f"its maker deletes it after use. Tripwire: {TRIPWIRE}."
    )


def _deny_record(dest: str, tree: str) -> Any:
    """Deny record whose EM render is the production deny text byte for byte. Imports lazily: hot-path budget."""
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        EscalationRoute,
    )

    text = _deny_reason(dest, tree)
    return AlternativeRecord(
        verdict_kind="deny",
        summary=text.split("\n", 1)[0],
        em_text=text,
        members=(
            AdaptableOffer(
                template="~/.coordinator-temp/",
                what_to_adapt="a clone destination under it, or under paths.scratch_root",
            ),
            EscalationRoute(
                report_what="why the clone must live inside a work tree",
                authorize_what="a git clone into a repo tree or a session scratchpad",
            ),
        ),
        guard_name="guard-self-clone-into-repo",
    )


def check(payload: Dict[str, Any]) -> Optional[Any]:
    """The deny record for a clone into a work tree or scratchpad, or None. Fails open on anything unparseable."""
    try:
        if (payload.get("tool_name") or "") not in MATCHERS:
            return None
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str) or "clone" not in command:
            return None
        cwd = payload.get("cwd")
        hit = _scan(command, cwd if isinstance(cwd, str) and cwd else None)
        if not hit:
            return None
        return _deny_record(*hit)
    except Exception:  # noqa: BLE001 -- a guard that cannot parse allows
        return None
