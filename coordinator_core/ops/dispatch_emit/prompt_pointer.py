"""Remove a staged-prompt pointer that was joined to the end of other text. Stdlib only: a leaf module."""

from __future__ import annotations

import re

__all__ = ["POINTER_TAIL", "strip_glued_pointers"]

#: The fixed end of a pointer sentence; a test pins it to the producers' constants.
POINTER_TAIL = ".md in full and follow it as the rest of this brief."

# trap: the lookbehind keeps a pointer after white space, which an agent reads, unchanged; the lookahead
# keeps a word ending in "Read" from starting a match that runs on to a later pointer.
_GLUED = re.compile(
    r"(?<=\S)Read (?:(?!Read )[^\n])*?[/\\]prompts[/\\][^\s/\\]+" + re.escape(POINTER_TAIL) + r"(?:\n(?=[`\s]|\Z))?"
)


def strip_glued_pointers(text: str) -> str:
    """`text` without any `Read <dir>/prompts/<name>` pointer sentence joined to preceding non-space text.

    The pointer's own trailing newline goes with it unless more text follows directly on the next line.
    """
    return _GLUED.sub("", text)
