"""Static operands for the recursive delete walker. No expansion is passed to a shell."""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from typing import Mapping

from coordinator_core.protected_rm_target import _brace_alternatives, _plain, _quote_pattern

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PS_NAME = rf"(?:(?i:env):)?{_NAME}"
_REFERENCE = re.compile(rf"\$(?:({_PS_NAME})|\{{({_PS_NAME})(:?[-?])?([^{{}}]*)\}})")
_ASSIGN = re.compile(rf"({_NAME})(\+?=)(.*)", re.S)
_PS_ASSIGN = re.compile(rf"\$({_PS_NAME})\s*=\s*(.*)", re.S)
_PS_VALUE = re.compile(rf"""\s*\$({_PS_NAME})\s*=\s*['"$]""")
# A marker cannot be part of an OS path. Drop it only after checking for an unknown input.
_MISSING = "\x00?"
_OPAQUE = "\x00!"
_LITERAL = "\x00$"
_LIMIT = 128
_MAX_BYTES = 65536
_BUILTINS = ("HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", "COORDINATOR_SETTINGS_HOME")
_DECLARATIONS = ("export", "local", "declare", "readonly", "typeset")
_PASSES_NAMES = ("ls", "find", "get-item", "get-childitem", "gi", "gci", "dir", "echo", "printf", "write-output")


class _LoopValues(list):
    """Each pattern in the loop header is expanded before the loop variable is read."""


class Bindings:
    """The values visible at this point in this command. Lists carry literal loop alternatives."""

    def __init__(self, env: Mapping[str, str] | None):
        self.env = os.environ if env is None else env
        self.values: dict[str, list[str]] = {}
        self.scopes: list[dict[str, list[str]]] = []
        self.blocks: list[tuple[dict[str, list[str]], list[str] | None]] = []
        self.filtered: dict[int, list[str]] = {}
        self.unknown = False
        self.remaining = _MAX_BYTES

    def _values(self, name: str, ps: bool) -> list[str]:
        if ps:
            key = "$" + name.casefold()
            if key in self.values:
                return self.values[key]
            if name.lower().startswith("env:"):
                name = name[4:]
            elif name.lower() == "home":
                name = "HOME"
            else:
                return [_MISSING]
        elif name in self.values:
            return self.values[name]
        value = self.env.get(name)
        if value is None and ps:
            value = self.env.get(name.upper())
        key = name.upper() if ps else name
        if value is None and key in _BUILTINS:
            value = os.environ.get(key)
        if value is None and key in ("HOME", "USERPROFILE"):
            value = os.path.expanduser("~")
        if value is None and key in ("TMPDIR", "TEMP", "TMP"):
            value = tempfile.gettempdir()
        return [value if isinstance(value, str) and "\x00" not in value else _MISSING]

    def expand(self, word: str, ps: bool = False) -> list[str]:
        """Substitute once. A binding already has its value at assignment time."""
        if "$" not in word:
            return [word]
        values = [""]
        pos = 0
        for match in _REFERENCE.finditer(word):
            prefix = word[pos:match.start()]
            if prefix.endswith("\x00"):
                continue
            quoted = prefix.endswith("\x00v")
            if quoted:
                prefix = prefix[:-2]
            if "$" in prefix:
                return [_OPAQUE]
            name, braced, op, arg = match.groups()
            if arg and not op:
                return [_OPAQUE]
            options = self._values(name or braced, ps)
            if not ps and not isinstance(options, _LoopValues) and (quoted or any("\x00" in v for v in options)):
                options = [_quote_pattern(_plain(v)) if quoted and _MISSING not in v else _plain(v) for v in options]
            if op:
                # ${name:?} aborts the shell for a missing or empty value.
                options = [arg if value == _MISSING or not value and op.startswith(":") else value
                           for value in options if not (op.endswith("?") and
                           (value == _MISSING or not value and op.startswith(":")))]
            if len(options) * len(values) > _LIMIT:
                return [_OPAQUE]
            self.remaining -= sum(len(p) + len(prefix) + len(v) + 1 for p in values for v in options)
            if self.remaining < 0:
                return [_OPAQUE]
            values = [p + prefix + v for p in values for v in options]
            pos = match.end()
        tail = word[pos:]
        if "$" in tail and _LITERAL not in tail:
            return [_OPAQUE]
        self.remaining -= len(tail) * len(values)
        if self.remaining < 0:
            return [_OPAQUE]
        return [v + tail for v in values]

    def _temporary(self, args: list[str]) -> list[str]:
        """Stand in for a newly made name, retaining its directory so a later .. still counts."""
        root = self._values("TMPDIR", False)[0] or tempfile.gettempdir()
        args = iter(args)
        for arg in args:
            if arg in ("-d", "-q", "--directory", "--tmpdir"):
                continue
            if arg == "-p" or arg.startswith("--tmpdir="):
                root = next(args, "") if arg == "-p" else arg.split("=", 1)[1]
            elif not arg.startswith("-") and "XXX" in arg and "/" in arg:
                root = arg.rsplit("/", 1)[0] or "/"
            elif arg.startswith("-") or "XXX" not in arg:
                return [_OPAQUE]
        return [p.rstrip("/\\") + "/mktemp-var" for p in self.expand(root)] if root else [_OPAQUE]

    def _assignment(self, value: str, parts: list[list[str]], at: int) -> list[str]:
        if value == "$" and at + 2 < len(parts):
            # Outside quotes the walker splits at each parenthesis.
            inner, end = parts[at+1:at+3]
            if inner[:2] == ["(", "mktemp"] and end == [")"]:
                return self._temporary(inner[2:])
        command = re.fullmatch(r"(?:\$\((mktemp\b[^()]*)\)|\x60(mktemp\b[^\x60]*)\x60)", value)
        if command:
            try:
                return self._temporary(shlex.split(command[1] or command[2])[1:])
            except ValueError:
                return [_OPAQUE]
        if "`" in value or "$(" in value:
            return [_OPAQUE]
        return self.expand(value)

    def remember(self, words: list[str], parts: list[list[str]], at: int,
                 separator: str, body: str, offset: int) -> None:
        if separator == "{":
            # A filter keeps the original items. A transforming stage does not.
            stage = parts[at - 1][0].rsplit("\\", 1)[-1].lower()
            items = self.filtered.get(at - 2)
            if items is None:
                source = self.source(parts[at - 2], True)
                items = [v for path in source for v in self.expand(path, True)] if len(source) <= _LIMIT else []
            if not items or len(items) > _LIMIT:
                items = [_OPAQUE]
            self.blocks.append((self.values, items if stage in ("where-object", "where", "?") else None))
            self.values = self.values.copy() if len(self.blocks) <= _LIMIT else {}
            self.values["$_"] = self.values["$psitem"] = items
        elif separator == "}" and self.blocks:
            self.values, filtered = self.blocks.pop()
            if filtered is not None:
                self.filtered[at] = filtered
        elif separator == "(":
            self.scopes.append(self.values)
            self.values = self.values.copy() if len(self.scopes) <= _LIMIT else {}
        elif separator == ")" and self.scopes:
            self.values = self.scopes.pop()
        if not words:
            return
        first = words[0]
        if first.lower() == "foreach" and at + 1 < len(parts):
            clause = parts[at+1]
            if len(clause) >= 3 and clause[1].startswith("$") and clause[2].lower() == "in":
                items = clause[3:]
                if items == ["@"] and at + 2 < len(parts):
                    items = parts[at+2][1:]
                self._loop(clause[1].lower(), [i for w in items for i in w.split(",") if i], True)
        elif first == "for" and len(words) > 1:
            self._loop(words[1], words[3:] if words[2:3] == ["in"] else [], False)
        elif first.startswith("$"):
            assigned = _PS_ASSIGN.fullmatch(" ".join(words))
            if assigned:
                name, rhs = assigned.groups()
                # A bare PowerShell RHS can run a command, even if it has no arguments.
                value = _PS_VALUE.match(body, offset) and "$(" not in rhs and "\x60" not in rhs
                self.values["$" + name.casefold()] = self.expand(rhs, True) if value else [_OPAQUE]
        elif first in ("read", "unset", "mapfile", "readarray", "getopts", "select"):
            for name in words[1:]:
                if re.fullmatch(_NAME, name):
                    self.values[name] = [_MISSING if first == "unset" else _OPAQUE]
        else:
            assignments = words[1:] if first in _DECLARATIONS else words
            if not assignments or "=" not in assignments[0]:
                return
            if "`" in assignments[0]:
                assignments = [" ".join(assignments)]
            if not all(_ASSIGN.fullmatch(item) for item in assignments):
                return
            for item in assignments:
                name, op, value = _ASSIGN.fullmatch(item).groups()
                uncertain = separator in ("||", "|", "&") or op != "="
                self.values[name] = [_OPAQUE] if uncertain else self._assignment(value, parts, at)

    def _loop(self, name: str, items: list[str], ps: bool) -> None:
        if not items or len(items) > _LIMIT or any("`" in item for item in items):
            self.values[name] = [_OPAQUE]
            return
        choices = items if ps else (alt for item in items for alt in _brace_alternatives(item))
        options = _LoopValues()
        for item in choices:
            options.extend(self.expand(item, ps))
            if len(options) > _LIMIT:
                self.values[name] = [_OPAQUE]
                return
        self.values[name] = options

    def source(self, words: list[str], ps: bool) -> list[str]:
        """The names being streamed, or the directory whose entries are being enumerated."""
        if not words:
            return [_OPAQUE]
        verb = words[0].replace("\\", "/").split("/")[-1].casefold()
        if verb not in _PASSES_NAMES:
            return words if ps and len(words) == 1 else [_OPAQUE]
        args = words[1:]
        if verb == "printf" and args and "%" in args[0]:
            args = args[1:]
        if verb == "find":
            args = args[:next((n for n, w in enumerate(args) if w.startswith("-") and w not in ("-H", "-L", "-P")),len(args))]
        paths = [w for w in args if not w.startswith("-")]
        if paths:
            return paths
        return [] if verb in ("echo", "printf") else [_OPAQUE]

    def paths(self, raw: str, ps: bool) -> list[str]:
        if ps and self.blocks and raw.casefold() in ("$_.fullname", "$psitem.fullname"):
            raw = "$_"
        values = self.expand(raw, ps)
        paths = []
        for path in values:
            if _OPAQUE in path or _MISSING in path:
                self.unknown = True
                path = path.replace(_MISSING, "").replace(_OPAQUE, "")
            if path and _LITERAL not in path:
                paths.append(path)
        return paths
