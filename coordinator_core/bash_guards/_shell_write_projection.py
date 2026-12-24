"""Which in-repo paths a Bash command writes, and with what text when the text is literal.

`shell_writes` applies the same filter the touch recorder applies
(`write_claim_record.record_write_claims`) so the XS lane budget and the commit
claim see the same target set. Reads only `cmd`; no subprocess.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling,
    split_unquoted_newlines,
)
from coordinator_core.bash_guards.write_claim_record import (
    _is_bare_heredoc_opener,
    _is_claimable_target,
    _rel_if_inside,
)


class ShellWrite(NamedTuple):
    """`body` is the literal heredoc text (each line newline-terminated), or None
    when the text is not statically known."""

    abs_path: str
    body: Optional[str]
    append: bool


_HEREDOC_OPENER_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_][A-Za-z0-9_]*))")
_SEGMENT_SPLIT_RE = re.compile(r"&&|;")


def _literal_heredoc(cmd: str):
    """Return `(head_line, body)` for a command with exactly one heredoc whose body
    is literal and nothing after its terminator, else None."""
    openers = list(_HEREDOC_OPENER_RE.finditer(cmd))
    if len(openers) != 1 or cmd.count("<<") != 1:
        return None
    m = openers[0]
    strip_tabs = bool(m.group(1))
    quoted = m.group(4) is None or "\\" in m.group(0)
    delim = m.group(2) or m.group(3) or m.group(4)
    head = cmd[: m.start()]
    rest = cmd[m.end() :]
    nl = rest.find("\n")
    if nl < 0:
        return None
    if rest[:nl].strip():
        return None
    lines = rest[nl + 1 :].split("\n")
    body_lines: List[str] = []
    end = None
    for i, line in enumerate(lines):
        cand = line.lstrip("\t") if strip_tabs else line
        if cand == delim:
            end = i
            break
        body_lines.append(cand if strip_tabs else line)
    if end is None or any(ln.strip() for ln in lines[end + 1 :]):
        return None
    body = "".join(ln + "\n" for ln in body_lines)
    if not quoted and ("$" in body or "`" in body):
        return None
    return head, body


def _body_targets(head: str) -> Dict[str, bool]:
    """Raw target tokens `{raw: append}` of a single `cat`/`tee` segment (optionally
    preceded by `cd` segments); empty for any other shape."""
    if "|" in head:
        return {}
    segs = _SEGMENT_SPLIT_RE.split(head)
    if not segs or any(s.strip().split(None, 1)[:1] != ["cd"] for s in segs[:-1] if s.strip()):
        return {}
    if exceeds_tokenizable_ceiling(segs[-1]):
        return {}
    try:
        toks = shlex.split(segs[-1])
    except ValueError:
        return {}
    if not toks or os.path.basename(toks[0]) not in ("cat", "tee"):
        return {}
    out: Dict[str, bool] = {}
    if os.path.basename(toks[0]) == "tee":
        append = any(t in ("-a", "--append") for t in toks[1:])
        for t in toks[1:]:
            if not t.startswith("-"):
                out[t] = append
        return out
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in (">", ">>") and i + 1 < len(toks):
            out[toks[i + 1]] = t == ">>"
            i += 2
            continue
        if t.startswith(">") and len(t) > 1 and not t.startswith(">&"):
            out[t.lstrip(">")] = t.startswith(">>")
        i += 1
    return out


_SEPARATORS = frozenset({"&&", ";", "||", "|", "&", ";;", "|&"})
_APPLY_VALUE_LONG = frozenset({"--directory", "--include", "--exclude", "--whitespace"})
_APPLY_NO_WRITE = frozenset({"--check", "--stat", "--numstat", "--summary"})
_PATCH_READ_CAP = 1 << 20


def _git_segments(cmd: str) -> List[List[str]]:
    """Token lists of each simple command; redirections dropped. Empty on a parse failure."""
    if exceeds_tokenizable_ceiling(cmd):
        return []
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return []
    segs: List[List[str]] = [[]]
    skip = False
    for t in toks:
        if t in _SEPARATORS or (t and not t.strip(";")):
            segs.append([])
            skip = False
            continue
        if skip:
            skip = False
            continue
        if t and (t[0] in "<>" or t.startswith("&>")):
            skip = t in (">", ">>", "<", "<<", "<<<", ">|", "&>", "&>>", ">&", "<&")
            if segs[-1] and segs[-1][-1].isdigit():
                segs[-1].pop()
            continue
        segs[-1].append(t)
    return segs


def _apply_patch_targets(patch: str, strip: int) -> Optional[List[str]]:
    """Destination paths named by a patch file's `+++` headers, or None if unreadable."""
    try:
        with open(patch, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(_PATCH_READ_CAP)
    except OSError:
        return None
    out: List[str] = []
    for line in text.splitlines():
        if not line.startswith("+++ "):
            continue
        path = line[4:].split("\t", 1)[0].strip()
        if not path or path == "/dev/null":
            continue
        parts = path.split("/")
        if strip:
            parts = parts[strip:]
        if parts:
            out.append("/".join(parts))
    return out


def _git_segment_specs(toks: List[str], cwd: str, root: str) -> List[str]:
    """Absolute paths a single `git ...` segment writes (root when the set is unknowable)."""
    i = 1
    gcwd = cwd
    while i < len(toks) and toks[i].startswith("-"):
        if toks[i] == "-C" and i + 1 < len(toks):
            gcwd = os.path.normpath(os.path.join(gcwd, toks[i + 1]))
            i += 2
        elif toks[i] in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(toks):
            i += 2
        else:
            i += 1
    if i >= len(toks):
        return []
    sub, args = toks[i], toks[i + 1 :]

    def absp(p: str) -> str:
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(gcwd, p))

    specs: List[str] = []
    if sub == "checkout":
        if "--" not in args:
            return []
        return [absp(s) for s in args[args.index("--") + 1 :]]
    if sub == "restore":
        staged_only = any(a in ("--staged", "-S") for a in args) and not any(
            a in ("--worktree", "-W") for a in args
        )
        if staged_only:
            return []
        dd = False
        skip = False
        for a in args:
            if skip:
                skip = False
            elif dd:
                specs.append(a)
            elif a == "--":
                dd = True
            elif a in ("-s", "--source"):
                skip = True
            elif a.startswith("--pathspec-from-file"):
                return [root]
            elif not a.startswith("-"):
                specs.append(a)
        return [absp(s) for s in specs] or [root]
    if sub == "apply":
        if any(a in _APPLY_NO_WRITE for a in args) or (
            "--cached" in args and "--index" not in args
        ):
            return []
        strip = 1
        patches: List[str] = []
        skip = False
        for k, a in enumerate(args):
            if skip:
                skip = False
            elif a == "-p" and k + 1 < len(args):
                skip = True
                strip = int(args[k + 1]) if args[k + 1].isdigit() else 1
            elif a.startswith("-p") and a[2:].isdigit():
                strip = int(a[2:])
            elif a in _APPLY_VALUE_LONG or a in ("-C",):
                skip = True
            elif a.startswith("-") and a != "-":
                continue
            else:
                patches.append(a)
        if not patches or "-" in patches:
            return [root]
        for p in patches:
            names = _apply_patch_targets(absp(p), strip)
            if names is None:
                return [root]
            specs.extend(absp(n) for n in names)
        return specs
    return []


def _git_writes(cmd: str, cwd: str, root: str) -> List[str]:
    paths: List[str] = []
    cur = cwd
    for toks in _git_segments(cmd):
        if not toks:
            continue
        if toks[0] == "cd" and len(toks) > 1:
            cur = os.path.normpath(toks[1] if os.path.isabs(toks[1]) else os.path.join(cur, toks[1]))
        elif os.path.basename(toks[0]) == "git":
            paths.extend(_git_segment_specs(toks, cur, root))
    return paths


_VERB_HINTS = ("rm", "perl", "patch", "truncate", "dd")
_PATCH_NO_WRITE = frozenset({"--dry-run", "-C", "--check", "--version", "-v"})
_PATCH_VALUE = frozenset({"-o", "--output", "-d", "--directory", "-r", "--reject-file", "-B", "-z", "-V", "-D", "-F", "-Y", "-g"})


def _positional(args: List[str], value_flags=frozenset()) -> List[str]:
    out: List[str] = []
    dd = False
    skip = False
    for a in args:
        if skip:
            skip = False
        elif dd:
            out.append(a)
        elif a == "--":
            dd = True
        elif a in value_flags:
            skip = True
        elif a.startswith("-") and a != "-":
            continue
        else:
            out.append(a)
    return out


def _perl_inplace_files(args: List[str]) -> List[str]:
    inplace = False
    have_script = False
    files: List[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
        elif files or (not a.startswith("-") and have_script):
            files.append(a)
        elif a.startswith("-") and len(a) > 1 and not a.startswith("--"):
            letters = a[1:]
            if "i" in letters:
                inplace = True
            if letters.endswith(("e", "E")):
                have_script = True
                skip = True
        elif not a.startswith("-"):
            have_script = True
    return files if inplace else []


def _verb_segment_specs(toks: List[str], cwd: str, root: str) -> List[str]:
    """Absolute paths a single `rm`/`perl -i`/`patch`/`truncate`/`dd of=` segment writes."""
    verb, args = os.path.basename(toks[0]), toks[1:]

    def absp(p: str) -> str:
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd, p))

    if verb == "rm":
        return [absp(p) for p in _positional(args)]
    if verb == "truncate":
        return [absp(p) for p in _positional(args, frozenset({"-s", "--size", "-r", "--reference"}))]
    if verb == "dd":
        return [absp(a[3:]) for a in args if a.startswith("of=") and len(a) > 3]
    if verb == "perl":
        return [absp(p) for p in _perl_inplace_files(args)]
    if verb == "patch":
        if any(a in _PATCH_NO_WRITE for a in args):
            return []
        strip = 0
        patch_file = None
        for k, a in enumerate(args):
            if a.startswith("-p") and a[2:].isdigit():
                strip = int(a[2:])
            elif a == "-p" and k + 1 < len(args) and args[k + 1].isdigit():
                strip = int(args[k + 1])
            elif a in ("-i", "--input") and k + 1 < len(args):
                patch_file = args[k + 1]
            elif a.startswith("--input="):
                patch_file = a[8:]
        pos = _positional(args, _PATCH_VALUE | {"-i", "--input", "-p"})
        if pos:
            return [absp(pos[0])]
        names = _apply_patch_targets(absp(patch_file), strip) if patch_file else None
        return [absp(n) for n in names] if names else [root]
    return []


def _verb_writes(cmd: str, cwd: str, root: str) -> List[str]:
    paths: List[str] = []
    cur = cwd
    for toks in _git_segments(cmd):
        if not toks:
            continue
        if toks[0] == "cd" and len(toks) > 1:
            cur = os.path.normpath(toks[1] if os.path.isabs(toks[1]) else os.path.join(cur, toks[1]))
        elif os.path.basename(toks[0]) in _VERB_HINTS:
            paths.extend(_verb_segment_specs(toks, cur, root))
    return paths


_DEST_FLAG_VERBS = frozenset({"cp", "mv", "install"})
#: `-g`/`-m`/`-o`/`-S` take an attached value, so a `t` after one of them (`-oroot`) is not `-t`.
_DEST_FLAG_RE = re.compile(r"^(?:--target-directory(?:=(.*))?|-(?:(?![gmoSt])[a-zA-Z])*t(.*))$")


def _dest_flag_writes(cmd: str, cwd: str) -> Tuple[Set[str], List[str]]:
    """For `cp`/`mv`/`install -t DIR` segments: the source operands, which are not destinations,
    and the absolute DIR of each. A name that is also the last operand of a segment without `-t`
    is a destination there, so it is not reported as a source."""
    sources: Set[str] = set()
    plain_dests: Set[str] = set()
    dests: List[str] = []
    cur = cwd
    for toks in _git_segments(split_unquoted_newlines(cmd)):
        if not toks:
            continue
        if toks[0] == "cd" and len(toks) > 1:
            cur = os.path.normpath(toks[1] if os.path.isabs(toks[1]) else os.path.join(cur, toks[1]))
            continue
        if os.path.basename(toks[0]) not in _DEST_FLAG_VERBS:
            continue
        dest = None
        operands: List[str] = []
        args = iter(toks[1:])
        for a in args:
            m = _DEST_FLAG_RE.match(a)
            if m:
                dest = m.group(1) or m.group(2) or next(args, None)
            elif not a.startswith("-"):
                operands.append(a)
        if dest:
            sources.update(operands)
            dests.append(os.path.normpath(dest if os.path.isabs(dest) else os.path.join(cur, dest)))
        elif operands:
            plain_dests.add(operands[-1])
    return sources - plain_dests, dests


_REDIRECT_TARGET_RE = re.compile(r"(?<![<>])(?:&>>?|\d*>\|?|\d*>>)\s*(?!&)([^\s;&|<>()]+)")
_TOKEN_REDIRECT_RE = re.compile(r"(?<![<>])(?:&>>?|\d*>>|\d*>\|?)(?!&)([^\s;&|<>()]*)")
_SEPARATOR_TOKEN_RE = re.compile(r"[;&|]+")
_SPAN_OPEN, _SPAN_CLOSE = "", ""
_SPAN_RE = re.compile(f"{_SPAN_OPEN}(\\d+){_SPAN_CLOSE}")
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _shell_view(cmd: str, heredoc_bodies_are_data: bool = True) -> Optional[Tuple[List[str], List[str]]]:
    """`(tokens, spans)` for `cmd`: the shared tokenizer's tokens over `cmd` with every heredoc body
    dropped and every quoted span swapped for an opaque marker word, so a quoted `<` or `>` and a
    heredoc body are data and only an unquoted operator is left to read as a redirect. `spans` holds
    the original quoted text each marker stands for (`_restore`). None when the command does not
    tokenize (an unterminated quote, past the tokenizer ceiling)."""
    from coordinator_core.bash_guards._command_tokenizer import tokenize_full_command

    out: List[str] = []
    spans: List[str] = []
    pending: List[str] = []
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\n" and pending:
            out.append("\n")
            i += 1
            while pending and i < n:
                end = cmd.find("\n", i)
                end = n if end < 0 else end
                if cmd[i:end].strip() == pending[0]:
                    pending.pop(0)
                i = end + 1 if end < n else n
            continue
        if c == "\\" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            j = i + 1
            while j < n and cmd[j] != c:
                j += 2 if (c == '"' and cmd[j] == "\\") else 1
            if j >= n:
                return None
            spans.append(cmd[i:j + 1])
            out.append(f"{_SPAN_OPEN}{len(spans) - 1}{_SPAN_CLOSE}")
            i = j + 1
            continue
        if cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        m = _HEREDOC_RE.match(cmd, i) if c == "<" else None
        if m:
            if heredoc_bodies_are_data:
                pending.append(m.group(2))
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(c)
        i += 1
    from coordinator_core.bash_guards._write_bump_sink_shapes import _host_is_windows

    tokens = tokenize_full_command("".join(out), preserve_windows_backslashes=_host_is_windows())
    return None if tokens is None else (tokens, spans)


def _restore(word: str, spans: List[str]) -> str:
    """`word` with each quoted-span marker replaced by the original quoted text."""
    return _SPAN_RE.sub(lambda m: spans[int(m.group(1))], word)


def _segments(tokens: List[str], spans: List[str]) -> List[Tuple[List[str], List[str]]]:
    """One `(words, redirect_targets)` per simple command: the tokenizer's control-operator tokens
    split the segments, and an unquoted redirect operator token (or one glued to a word, as in
    `echo x>f`) moves its target out of the words. A duplication such as `2>&1` names no target."""
    out: List[Tuple[List[str], List[str]]] = []
    words: List[str] = []
    targets: List[str] = []
    k = 0
    while k <= len(tokens):
        tok = tokens[k] if k < len(tokens) else None
        if tok is None or _SEPARATOR_TOKEN_RE.fullmatch(tok):
            if words or targets:
                out.append((words, targets))
            words, targets = [], []
            k += 1
            continue
        matches = list(_TOKEN_REDIRECT_RE.finditer(tok))
        if not matches:
            words.append(_restore(tok, spans))
            k += 1
            continue
        for m in matches:
            target = m.group(1)
            if not target and m is matches[-1] and k + 1 < len(tokens) and not _SEPARATOR_TOKEN_RE.fullmatch(tokens[k + 1]):
                k += 1
                target = tokens[k]
            if target:
                targets.append(_restore(target, spans).strip("'\""))
        k += 1
    return out


def redirect_targets(cmd: str, heredoc_bodies_are_data: bool = False) -> List[str]:
    """Every file an unquoted redirect operator of `cmd` writes. A quoted `>` names none; a heredoc
    body is read as shell (an interpreter fed `bash -s <<EOF` can run it) unless
    `heredoc_bodies_are_data`. A command that does not tokenize falls back to the raw-text pattern,
    which over-reports."""
    view = _shell_view(cmd, heredoc_bodies_are_data)
    if view is None:
        return [m.group(1).strip("'\"") for m in _REDIRECT_TARGET_RE.finditer(cmd)]
    return [t for _, targets in _segments(*view) for t in targets]


def _posix(path: str) -> str:
    """`os.path.normpath` emits backslashes on Windows; git/verb targets cross the projection
    boundary with '/' so every consumer sees one separator for them. Trap: literal-redirect targets
    in `shell_writes` still carry the native separator, so the two kinds differ on Windows."""
    return path.replace(os.sep, "/") if os.sep != "/" else path


def shell_writes(cmd: str, cwd: str, root: str, with_git: bool = False) -> List[ShellWrite]:
    """Every in-repo write target of `cmd`, deduplicated, in encounter order. `with_git` adds the
    pathspecs of `git checkout --/restore/apply`; the pre-fire XS budget leaves it off,
    since those targets carry no projectable body and would be denied as unmeasurable.
    `git add` and `git commit` record work already on disk, so they are never write targets;
    neither is a `mkdir` operand, which names a directory and writes no content."""
    if not cmd or not cmd.strip() or not root:
        return []
    try:
        from coordinator_core.bash_guards.bump_outside_repo_write import (
            _iter_write_sink_candidates,
        )

        lit = _literal_heredoc(cmd)
        body_for = _body_targets(lit[0]) if lit else {}
        out: Dict[str, ShellWrite] = {}
        skip_next = False
        sources, dests = _dest_flag_writes(cmd, cwd)
        redirected: Optional[List[str]] = None
        for resolved, head_base, raw in _iter_write_sink_candidates(cmd, cwd):
            if skip_next:
                skip_next = False
                continue
            if _is_bare_heredoc_opener(raw):
                skip_next = True
                continue
            if head_base == "mkdir" or (head_base in _DEST_FLAG_VERBS and raw in sources):
                if redirected is None:
                    redirected = redirect_targets(cmd)
                if raw not in redirected:
                    continue
            if not _is_claimable_target(raw, head_base, resolved):
                continue
            if _rel_if_inside(resolved, root) is None or resolved in out:
                continue
            if lit and raw in body_for and head_base in ("cat", "tee"):
                out[resolved] = ShellWrite(resolved, lit[1], body_for[raw])
            else:
                out[resolved] = ShellWrite(resolved, None, False)
        for d in dests:
            if _rel_if_inside(d, root) is not None and d not in out:
                out[d] = ShellWrite(d, None, False)
        seen = {_posix(k) for k in out}
        if with_git and "git" in cmd:
            for p in _git_writes(cmd, cwd, root):
                q = _posix(p)
                if _rel_if_inside(p, root) is not None and q not in seen:
                    seen.add(q)
                    out[q] = ShellWrite(q, None, False)
        if with_git and any(v in cmd for v in _VERB_HINTS):
            for p in _verb_writes(cmd, cwd, root):
                q = _posix(p)
                if _rel_if_inside(p, root) is not None and q not in seen:
                    seen.add(q)
                    out[q] = ShellWrite(q, None, False)
        return list(out.values())
    except Exception:  # noqa: BLE001 -- best-effort, never raise into a guard
        return []
