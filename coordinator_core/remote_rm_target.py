"""coordinator_core.remote_rm_target -- a recursive delete, or a deleting `find`, that `ssh` runs on another box.

Judged from the command's text and the machine registry alone, so the engine, the fallback and the launcher give the
same answer, late or in time. The rules are pinned by `warm/tests/remote_delete_forms.py`, which the launcher shares.
invariant: no path in a remote command is looked up on this box."""

from __future__ import annotations

import re
from typing import List, NamedTuple, Optional, Set, Tuple

from coordinator_core.protected_rm_target import (
    _DELETE_WORD_RE, _HOME_PREFIX_RE, _MAX_COMMAND, _POSIX_SHELLS, _PS_HOSTS, _ROOT_SPELLING_RE, _SCRATCH_NAMES,
    StorageRoots, _as_judged, _canonical, _full_names, _home_paths, _list_values, _nested_command, _quoted_segments,
    _registry_texts, _verb_and_args, protected_target,
)

_SSH_RE = re.compile(r"\bssh\b", re.IGNORECASE | re.ASCII)
#: The options of ssh that take a value, attached or as the next word.
_VALUE_OPTIONS = "BbcDEeFIiJLlmOoPpQRSWw"
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)[ \t]*('[^']*'|\"[^\"]*\"|[A-Za-z0-9_.+-]+)")
_PIPED_RE = re.compile(r"(?<!\|)\|&?\s*(?:\w+\s+)*(?:\S*[/\\])?ssh\b", re.IGNORECASE)
_REDIRECT_RE = re.compile(r"\d*(?:>>?|<)")
_MAX_DEPTH = 4

_HOME_RE = re.compile(r"(?:(?:/system/volumes/data)?/(?:home|users)/[^/]+|[a-z]:/users/[^/]+|/root)(?=/|$)")
_HOLDER_RE = re.compile(r"/(?:system/volumes/data/)?(?:home|users)|[a-z]:/users|/mnt|/media|/run/media")
_MOUNT_RE = re.compile(r"/mnt/[^/]+|/(?:run/)?media/[^/]+(?:/[^/]+)?")
_FREE_IN_HOME = frozenset({"builds"}) | _SCRATCH_NAMES
_REPO_PARENT_RE = re.compile(r"~/(?:dev|x)|[a-z]:/(?:dev|x)?")
_LIST_RE = re.compile(
    rb"^[ \t]*remote_roots\.(?P<host>[^\s=]+)[ \t]*=[ \t]*(?:(?P<open>\[)|(?P<quote>[\"'])(?P<value>.*?)(?P=quote))",
    re.MULTILINE)
#: The key whose list holds for every box.
_ANY = "any"

_ROOT, _HOME = "is a whole drive or filesystem", "is a home folder"
_HOLDER = "holds the home folders or the drives"
#: A test that narrows a deleting `find` does not lift these.
_WHOLE = frozenset({_ROOT, _HOME, _HOLDER})


class Remote(NamedTuple):
    host: str
    words: List[str]
    script: Optional[str]  # a here-string
    address: str  # of `-o HostName=`

    @property
    def names(self) -> str:
        return (self.host + " " + self.address).rstrip()


def _heredocs(cmd: str) -> Tuple[str, List[Tuple[str, str]]]:
    """`cmd` without its heredoc bodies, and (the line that opens it, body) for each. One that never closes stays."""
    kept: List[str] = []
    found: List[Tuple[str, str]] = []
    lines, at = cmd.split("\n"), 0
    while at < len(lines):
        line = lines[at]
        kept.append(line)
        at += 1
        intro = _HEREDOC_RE.search(line)
        if not intro:
            continue
        tag = intro[2][1:-1] if intro[2][0] in "'\"" else intro[2]
        end = next((i for i in range(at, len(lines)) if (lines[i].lstrip("\t") if intro[1] else lines[i]) == tag), None)
        if end is not None:
            found.append((line, "\n".join(lines[at:end])))
            at = end + 1
    return "\n".join(kept), found


def _ssh(args: List[str]) -> Optional[Remote]:
    """The host and the remote command of `ssh ARGS`, the local redirections taken out."""
    words: List[str] = []
    script: Optional[str] = None
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word.startswith("<<<"):
            script = word[3:] or " ".join(args[i : i + 1])
            i += 0 if word[3:] else 1
        elif _REDIRECT_RE.match(word):
            i += 1 if word.endswith((">", "<", "<<-")) else 0
        else:
            words.append(word)
    host = address = ""
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--":
            i += 1
            if not host and i < len(words):
                host = words[i]
                i += 1
            break
        if len(word) > 1 and word[0] == "-":
            valued = next((at for at, letter in enumerate(word) if at and letter in _VALUE_OPTIONS), 0)
            value = word[valued + 1 :] or "".join(words[i + 1 : i + 2])
            named = re.match(r"hostname[= ]\s*(\S+)", value, re.IGNORECASE) if valued and word[valued] == "o" else None
            address = address or (named[1].casefold() if named else "")
            i += 2 if valued == len(word) - 1 else 1
        elif not host:
            host = word
            i += 1
        else:
            break
    if not host:
        return None
    host = re.sub(r"^ssh://", "", host).rsplit("@", 1)[-1]
    return Remote(re.sub(r":\d+/?$", "", host).casefold(), words[i:], script, address)


def _reads_script(words: List[str]) -> bool:
    """The remote side runs what comes in on its standard input."""
    if not words:
        return True
    for segment in _quoted_segments(" ".join(words)):
        verb, args = _verb_and_args(segment)
        if verb in _POSIX_SHELLS and ("-s" in args or all(a.startswith("-") for a in args) and not _nested_command(verb, args)):
            return True
        if verb in _PS_HOSTS and (_nested_command(verb, args) or "-") == "-" and "-file" not in map(str.lower, args):
            return True
    return False


def _drive(canonical: str) -> str:
    """Git Bash on a Windows box writes `E:/x` as `/e/x`."""
    return re.sub(r"^/([a-zA-Z])(?:/|$)", r"\1:/", canonical)


def _place(canonical: str) -> str:
    """The comparison key: any home folder is `~`, upper and lower case are one."""
    key = canonical.rstrip("/").casefold() or "/"
    for home in filter(None, map(_canonical, _home_paths())):
        home = home.rstrip("/").casefold()
        if home and (key == home or key.startswith(home + "/")):
            return "~" + key[len(home) :]
    return _HOME_RE.sub("~", key, count=1) if _HOME_RE.match(key) else key


class _Lists:
    """What the registry says about other boxes; read once per command."""

    def __init__(self) -> None:
        self._by_host: Optional[List[Tuple[str, str, bool]]] = None
        self._repos: Optional[Set[str]] = None

    def of(self, host: str) -> List[Tuple[str, bool]]:
        """`gipsy` also names `gipsy-lan`, `gipsy.local` and `control-gipsy`. `host` is one name, or two with a blank."""
        if self._by_host is None:
            self._by_host = []
            for text in map(_full_names, _registry_texts()[0]):
                for line in _LIST_RE.finditer(text):
                    for raw in _list_values(text, line.end()) if line["open"] else [line["value"]]:
                        self._add(line["host"].decode("utf-8", "replace").casefold(), raw.decode("utf-8", "replace"))
        return [(root, deep) for name, root, deep in self._by_host if name == _ANY
                or re.search(r"(?:^|[-. ])" + re.escape(name) + r"(?:$|[-. ])", host)]

    def _add(self, host: str, entry: str) -> None:
        deep = entry.endswith(("/*", "\\*"))
        folder = _HOME_PREFIX_RE.sub(lambda _m: _home(), entry[:-2] if deep else entry)
        canonical = _canonical(folder) if folder and not re.search(r"[*?$]", folder) else None
        if canonical and self._by_host is not None:
            self._by_host.append((host, _place(_drive(canonical)), deep))

    def repos(self) -> Set[str]:
        if self._repos is None:
            self._repos = {key.rstrip("/").rsplit("/", 1)[-1].casefold() for key in StorageRoots().by_name.repos}
        return self._repos


def _home() -> str:
    return (_home_paths() or ["/home/unknown"])[0]


def _reason(canonical: str, host: str, lists: _Lists) -> Optional[str]:
    canonical = _drive(canonical)
    if _ROOT_SPELLING_RE.match(canonical):
        return _ROOT
    key = _place(canonical)
    if key == "~":
        return _HOME
    if _HOLDER_RE.fullmatch(key):
        return _HOLDER
    if _MOUNT_RE.fullmatch(key):
        return _ROOT
    parent, _, name = key.rpartition("/")
    for root, deep in lists.of(host):
        if root == key or root.startswith(key + "/") or (deep and root == parent):
            return "is or holds a protected folder of that box"
    parts = key.split("/")
    if not _SCRATCH_NAMES.isdisjoint(parts):
        return None
    if ".git" in parts:
        return "is part of a repository's .git"
    if parent == "~" and name not in _FREE_IN_HOME:
        return "is a folder directly in the home folder (~/scratch, ~/builds and ~/tmp are free)"
    if _REPO_PARENT_RE.fullmatch(key):
        return "is a folder that holds repositories"
    if _REPO_PARENT_RE.fullmatch(parent + "/" if parent.endswith(":") else parent) and name in lists.repos():
        return "has the name of one of our repositories"
    return None


def _on_the_other_box(host: str, text: str, lists: _Lists, depth: int) -> Optional[Tuple[str, str, str]]:
    text = re.sub(r"\\(?=[$~])", "", text)
    beyond = _find(text, lists, depth + 1)
    if beyond:
        return beyond
    judged = _as_judged(text)
    for finds in (False, True):
        if not ("find" in judged.lower() if finds else _DELETE_WORD_RE.search(judged)):
            continue
        found = protected_target(
            judged, "", lambda canonical, _contents, _texts: _reason(canonical, host, lists), base=_canonical(_home()),
            askable=lambda _path: False, finds=finds, lifted=_lifted,
        )
        if found:
            return host.split(" ")[0], found[0], found[1]
    return None


def _lifted(reason: Optional[str], _canonical_path: str, narrowed: bool, _judge: object) -> Optional[str]:
    """`_find_reason` for another box."""
    return reason if reason in _WHOLE or not narrowed else None


def _find(cmd: str, lists: _Lists, depth: int) -> Optional[Tuple[str, str, str]]:
    if depth > _MAX_DEPTH or not _SSH_RE.search(cmd):
        return None
    text, docs = _heredocs(cmd)
    for intro, body in docs:
        for words in _quoted_segments(intro):
            verb, args = _verb_and_args(words)
            remote = _ssh(args) if verb == "ssh" else None
            if remote and _reads_script(remote.words):
                found = _on_the_other_box(remote.names, " ".join(remote.words) + "\n" + body, lists, depth)
                if found:
                    return found
    before: List[str] = []
    for words in _quoted_segments(text):
        verb, args = _verb_and_args(words[1:] if words[:1] in (["("], [")"]) else words)
        found = None
        if verb in _POSIX_SHELLS or verb in _PS_HOSTS:
            found = _find(_nested_command(verb, args) or "", lists, depth + 1)
        elif verb == "ssh":
            remote = _ssh(args)
            if remote:
                script = remote.script
                if script is None and before and _PIPED_RE.search(text):
                    script = " ".join(before)
                sent = " ".join(remote.words)
                if script and _reads_script(remote.words):
                    sent += "\n" + script
                found = _on_the_other_box(remote.names, sent, lists, depth)
        if found:
            return found
        if words:
            before = args if verb in ("echo", "printf") else []
    return None


def remote_refusal(cmd: str) -> Optional[str]:
    """The refusal text for a recursive delete in `cmd` that ssh runs elsewhere and that names a protected folder there."""
    if len(cmd) > _MAX_COMMAND or not _SSH_RE.search(cmd):
        return None
    found = _find(cmd.replace("\r\n", "\n").replace("\\\n", " "), _Lists(), 0)
    if not found:
        return None
    return ("BLOCKED: over ssh to '%s', the delete of '%s' %s; no guard there checks it. "
            "Name a folder inside it, or ask a session on that box." % (found[0][:100], found[1][:300], found[2]))
