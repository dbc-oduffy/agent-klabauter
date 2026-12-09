"""Renders a sizing YAML so every copied absolute path carries the abs-path gate's line marker.

An ask or relayed text can quote a machine path verbatim. The sizing keeps that value byte-for-byte
(parsed-value equality); each rendered line that holds such a path gets a trailing YAML comment
`# abs-path-ok: verbatim ask quote`, the same-line escape the abs-path gate honours on a sizing.
A multi-line value is rendered as a block scalar, which the gate exempts and no comment may enter.
"""

from __future__ import annotations

from typing import Any, Optional

import yaml

CITATION_MARKER = "abs-path-ok: verbatim ask quote"
_COMMENT = f"  # {CITATION_MARKER}"
_SCRATCH_NAME = "sizing.yaml"


class _SizingDumper(yaml.SafeDumper):
    """SafeDumper rendering a multi-line string as a literal block scalar."""


def _str_representer(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_SizingDumper.add_representer(str, _str_representer)


def _finding_lines(text: str) -> "list[tuple[int, str]]":
    from coordinator_core.ops.session.guard_concrete_path_citations import detect_in_text

    return [(f.line, f.matched) for f in detect_in_text(text, _SCRATCH_NAME)]


def _annotate(text: str, wanted: Optional["set[str]"]) -> str:
    """`text` with the marker appended to each line holding a gate finding (only a finding whose matched
    text is in `wanted` when given); `text` unchanged when no parsed value would stay equal."""
    if not any(token in text for token in ("\\", ":/", "/Users/", "/home/")):
        return text
    lines = text.split("\n")
    changed = False
    for number, matched in _finding_lines(text):
        idx = number - 1
        if not 0 <= idx < len(lines) or CITATION_MARKER in lines[idx] or "abs-path-ok:" in lines[idx]:
            continue
        if wanted is not None and matched not in wanted:
            continue
        lines[idx] = lines[idx].rstrip("\r") + _COMMENT + ("\r" if lines[idx].endswith("\r") else "")
        changed = True
    if not changed:
        return text
    annotated = "\n".join(lines)
    try:
        if yaml.safe_load(annotated) != yaml.safe_load(text):
            return text
    except yaml.YAMLError:
        return text
    return annotated


def cite_copied_paths(text: str) -> str:
    """`text` (sizing YAML rendered from an ask) with the gate marker on every line carrying an absolute path."""
    return _annotate(text, None)


def recite_marked_paths(old_text: str, new_text: str) -> str:
    """`new_text` with the marker restored on each line carrying a path that was marked in `old_text`.

    A rewrite that re-dumps a sizing drops its comments; this keeps only paths `old_text` already cited."""
    old_lines = old_text.split("\n")
    wanted = {
        matched
        for number, matched in _finding_lines(old_text.replace(_COMMENT, ""))
        if 0 < number <= len(old_lines) and CITATION_MARKER in old_lines[number - 1]
    }
    return _annotate(new_text, wanted) if wanted else new_text


def dump_sizing(doc: Any) -> str:
    """The sizing mapping as YAML text: one line per scalar, multi-line values as block scalars, copied paths cited."""
    text = yaml.dump(
        doc, Dumper=_SizingDumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100000
    )
    return cite_copied_paths(text)
