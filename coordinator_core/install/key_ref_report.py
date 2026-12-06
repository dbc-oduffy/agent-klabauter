"""Report authorized_keys lines that name the legacy settings home outside a relay forced command."""

from __future__ import annotations

import re

_BLOB = re.compile(r"(?<!\S)(ssh-\S+|ecdsa-\S+|sk-\S+)\s+(\S+)")


def shorten_key_blob(line: str) -> str:
    """Return `line` with the base64 key blob reduced to the key type and the blob's last 8 characters."""
    def _short(m: "re.Match[str]") -> str:
        blob = m.group(2)
        return f"{m.group(1)} ...{blob[-8:]}"

    return _BLOB.sub(_short, line, count=1)


def key_ref_lines(data: bytes) -> list[tuple[int, str]]:
    """Return (1-based line number, shortened line) for each non-comment authorized_keys line
    that still names the legacy path after the relay rewrite, so the operator can edit it by hand."""
    from coordinator_core.install.settings_home_cutover import _OLD, _rewrite_key_line

    text = data.decode("utf-8", "surrogateescape")
    out: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        if _OLD.search(_rewrite_key_line(line)):
            out.append((number, shorten_key_blob(line)))
    return out
