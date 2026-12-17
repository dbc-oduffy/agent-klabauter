"""The one plan-spine dumper and the whole-spine parse gate every spine writer routes through."""

from __future__ import annotations

from typing import Any

import yaml


class SpineWriteRefused(ValueError):
    """Raised when a spine body would not safe_load as a list of mappings; nothing was written."""


class SpineDumper(yaml.SafeDumper):
    """SafeDumper subclass with the literal-block str representer.

    A subclass, never `yaml.SafeDumper` itself: the engine process is warm and
    every other op dumping YAML shares that class object, so registering a
    representer on it directly would leak this style into their dumps.
    """


def _str_representer(dumper: yaml.Dumper, data: str) -> yaml.ScalarNode:
    """Emit a multi-line string as a literal block scalar; single-line strings keep PyYAML's own quoting."""
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


SpineDumper.add_representer(str, _str_representer)
# A spine row is read on its own, so an anchor shared across rows strands every alias outside it.
SpineDumper.ignore_aliases = lambda self, data: True


def dump_spine_rows(rows: list) -> str:
    """Serialize spine rows to fence-body YAML text through the one dumper."""
    return yaml.dump(
        rows,
        Dumper=SpineDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=4096,
    )


def render_spine_scalar(value: Any) -> str:
    """Render one scalar as a single-line YAML value, quoted by PyYAML when its text needs it.

    A multi-line string comes back double-quoted on one line, never as a block scalar.
    """
    style = '"' if isinstance(value, str) and ("\n" in value or "\r" in value) else None
    text = yaml.safe_dump(
        value, default_flow_style=True, allow_unicode=True, width=2**31 - 1, default_style=style
    )
    text = text.rstrip("\n")
    if text.endswith("\n..."):
        text = text[: -len("\n...")]
    return text.rstrip("\n")


def assert_spine_parses(body: str) -> list:
    """Return the rows of a fenced spine body, or raise SpineWriteRefused naming the YAML error and line."""
    try:
        rows = yaml.safe_load(body)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1} of the fenced block" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc)
        raise SpineWriteRefused(
            f"spine write refused: body does not parse as YAML{where}: {problem}"
        ) from exc
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise SpineWriteRefused("spine write refused: body is not a YAML list")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SpineWriteRefused(
                f"spine write refused: row {index + 1} is {type(row).__name__}, not a mapping"
            )
    return rows


def splice_spine(old_text: str, span: tuple[int, int], new_body: str) -> str:
    """Replace `old_text[span]` with `new_body` after the whole body passes assert_spine_parses."""
    assert_spine_parses(new_body)
    start, end = span
    return old_text[:start] + new_body + old_text[end:]
