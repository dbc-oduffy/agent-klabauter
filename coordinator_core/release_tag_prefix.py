"""Reads a repo's declared `tag_prefix` and builds the version-tag stem from it.

The canonical prefix excludes the `v` (`agent-coordinator-`); the stem is the
prefix plus `v` (`agent-coordinator-v`), so a tag is `<stem><semver>`.
"""

from __future__ import annotations

import re
from pathlib import Path

CONFIG_NAME = "coordinator.local.md"


class TagPrefixError(ValueError):
    """The config declares a tag_prefix that cannot be used, or cannot be read."""


def normalize_tag_prefix(prefix: str) -> str:
    """Drop one trailing `v` that closes the prefix (`rel-v` -> `rel-`, `v` -> ``)."""
    return re.sub(r"(^|-)v$", r"\1", prefix)


def tag_stem(prefix: str) -> str:
    """The text preceding the version digits in a tag; accepts either prefix form."""
    return normalize_tag_prefix(prefix) + "v"


def parse_tag_prefix(text: str, source: str = CONFIG_NAME) -> str:
    """First `tag_prefix:` in the first frontmatter block, normalized; `` when absent.

    A quoted value raises TagPrefixError naming `source`.
    """
    fence_count = 0
    for line in text.splitlines():
        if line.rstrip() == "---":
            fence_count += 1
            if fence_count >= 2:
                break
            continue
        if fence_count == 1 and line.startswith("tag_prefix:"):
            value = line.split(":", 1)[1]
            hash_idx = value.find("#")
            if hash_idx != -1 and (hash_idx == 0 or value[hash_idx - 1] in " \t"):
                value = value[:hash_idx]
            value = value.strip()
            if "'" in value or '"' in value:
                raise TagPrefixError(
                    f"tag_prefix in {source} must be unquoted (got: {value})"
                )
            return normalize_tag_prefix(value)
    return ""


def read_tag_prefix(repo_root: str | Path) -> str:
    """The normalized tag_prefix `<repo_root>/coordinator.local.md` declares.

    An absent file or key gives ``; a file that exists but cannot be read raises
    TagPrefixError.
    """
    path = Path(repo_root) / CONFIG_NAME
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TagPrefixError(f"cannot read {path}: {exc}") from exc
    return parse_tag_prefix(text, str(path))
