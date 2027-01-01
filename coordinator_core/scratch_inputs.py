"""Scratch inputs in code, data files and machine-local keys, for op ``box.scratch_inputs``.

Pure functions over text: no filesystem access and no settings lookup. ``scratch_reads`` is the one path rule.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from typing import Iterator, NamedTuple

import yaml

from coordinator_core.frontmatter import yaml_load
from coordinator_core.scratch_reads import _HOME_HEAD, scratch_reads

__all__ = ["InputRead", "code_reads", "data_scannable", "data_reads", "is_data_key", "looks_secret"]


class InputRead(NamedTuple):
    """One scratch input: a source line (code) or a key path (data), and the "/"-separated path."""

    line: int | None
    key: str | None
    path: str


_SEP = r"(?:/|\\{1,2})"
_STATE_SCRATCH = re.compile(
    rf"(?<![\w.-])state{_SEP}scratch(?![\w.-])"
    r"""|(["'])state\1(\s*[/,]\s*)(["'])scratch\3"""
)
_DATA_SUFFIXES = frozenset({".json", ".yaml", ".yml", ".toml"})
_OUTPUT_WORDS = frozenset(
    "out output outputs dest destination save log logs cache tmp temp report reports result results capture captures "
    "export build run runs scratch staging".split()
)
_INPUT_WORDS = frozenset(
    "input inputs model models weights checkpoint ckpt data dataset datasets corpus asset assets reference credential "
    "credentials token secret key cert env venv environment python interpreter config settings source src".split()
)
_VARIABLE = re.compile(r"(?:\$\{[^}]*\}|\$env:\w+|\$[A-Za-z_]\w*|\{[^}]*\}|%[^%/\\]*%)(?=[/\\])")
_SCRATCH_ROOT_VAR = "${paths.scratch_root}"
_NOT_DATA_PREFIXES = (
    "repos.", "engine.working_repos.", "external_workspaces.", "plugin.mirrors.", "publish.", "repo_bundle."
)
_NOT_DATA_WORDS = frozenset("scratch staging build builds tmp temp cache log logs out output run runs".split())


def _unstate(match: re.Match) -> str:
    if match.group(1) is None:
        return "scratch"
    # The dropped separator's newlines stay, so every later line keeps its number.
    quote = match.group(3)
    return "\n" * match.group(2).count("\n") + f"{quote}scratch{quote}"


def _restate(path: str) -> str:
    return re.sub(r"(^|/)scratch(?=/|$)", r"\1state/scratch", path, count=1)


def code_reads(rel_path, text, *, repo_root, scratch_root) -> list[InputRead]:
    """Scratch inputs a code file reads, ``state/scratch`` included, ordered by line."""
    scratch_root = scratch_root or ""
    plain = scratch_reads(rel_path, text, repo_root=repo_root, scratch_root=scratch_root)
    hits = set(plain)
    rewritten, count = _STATE_SCRATCH.subn(_unstate, text)
    if count:
        again = scratch_reads(rel_path, rewritten, repo_root=repo_root, scratch_root=scratch_root)
        hits.update(hit._replace(path=_restate(hit.path)) for hit in again if hit not in plain)
    return [InputRead(hit.line, None, hit.path) for hit in sorted(hits)]


def data_scannable(rel_path) -> bool:
    """True when ``data_reads`` parses this file type."""
    return os.path.splitext(str(rel_path))[1].lower() in _DATA_SUFFIXES


def _words(name: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])|([A-Z])([A-Z][a-z])", r"\1\3 \2\4", name)
    return set(re.split(r"[\W_]+", spaced.lower())) - {""}


def _documents(suffix: str, text: str) -> list:
    if suffix == ".json":
        return [json.loads(text)]
    if suffix == ".toml":
        return [tomllib.loads(text)]
    return list(yaml.load_all(text, Loader=yaml_load.SAFE_LOADER))


def _leaves(document) -> Iterator[tuple[str, str, frozenset[str], str]]:
    """``(key path, own key, words on the path, value)`` for every string leaf, in document order."""
    seen: set[int] = set()
    stack = [("", "", frozenset(), document)]
    while stack:
        where, own, words, node = stack.pop()
        if isinstance(node, str):
            yield where, own, words, node
        elif isinstance(node, (dict, list)) and id(node) not in seen:
            seen.add(id(node))
            if isinstance(node, dict):
                children = [
                    (f"{where}.{k}" if where else str(k), str(k), words | _words(str(k)), v) for k, v in node.items()
                ]
            else:
                children = [(f"{where}[{i}]", own, words, v) for i, v in enumerate(node)]
            stack.extend(reversed(children))


def _split_variable(value: str) -> tuple[str, str]:
    """``(leading variable, rest)``; the home spellings stay in the rest for the detector to expand."""
    found = None if _HOME_HEAD.match(value) else _VARIABLE.match(value)
    if not found:
        return "", value
    return found.group(), value[found.end() :].lstrip("/\\")


def data_reads(rel_path, text, *, repo_root, scratch_root) -> list[InputRead] | None:
    """Scratch inputs a JSON, YAML or TOML file names, or None when it cannot be parsed."""
    stem, suffix = os.path.splitext(os.path.basename(str(rel_path)))
    try:
        documents = _documents(suffix.lower(), text)
    except Exception:  # noqa: BLE001 -- every parser failure, RecursionError included, means "unparsed"
        return None
    stem_words = _words(stem)
    kept: list[tuple[str, str]] = []
    probe: list[str] = []
    for document in documents:
        for where, own, words, value in _leaves(document):
            if "\n" in value or "\r" in value or _words(own) & _OUTPUT_WORDS:
                continue
            if not (stem_words | words) & _INPUT_WORDS:
                continue
            variable, rest = _split_variable(value)
            if variable == _SCRATCH_ROOT_VAR:
                rest = f"scratch/{rest}"
            kept.append((where, variable))
            probe.append(f"open({rest!r})")
    rows = []
    for hit in code_reads("probe.py", "\n".join(probe), repo_root=repo_root, scratch_root=scratch_root):
        where, variable = kept[hit.line - 1]
        if variable == _SCRATCH_ROOT_VAR:
            path = variable + hit.path.removeprefix("scratch")
        else:
            path = f"{variable}/{hit.path}" if variable else hit.path
        rows.append(InputRead(None, where, path))
    return rows


def is_data_key(key) -> bool:
    """True when a machine-local key names data; the caller has already placed its value in scratch."""
    if key.startswith("stores.") and key.endswith(".path"):
        return True
    if key.startswith(_NOT_DATA_PREFIXES) or "provenance" in key.split("."):
        return False
    return not _NOT_DATA_WORDS & set(re.split(r"[._]", key))


def looks_secret(text) -> bool:
    """True when ``text`` matches a credential pattern of the landing scanner."""
    # Imported here: loading coordinator_core.ops loads the op modules, one of which imports this module.
    from coordinator_core.ops.dispatch_emit.landing_secrets import _PATTERNS

    return any(pattern.search(text) for _label, pattern in _PATTERNS)
