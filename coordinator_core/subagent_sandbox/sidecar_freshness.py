"""Engine-issued freshness token for a provisioned run-report sidecar.

A consumer that reads a reused sidecar for a verdict must prove the sidecar
belongs to the dispatch it is judging. ``issue_token`` is called only by
``provision_report`` at provisioning; emitters never invent a token. The token
is a lowercase hex string, the same plain-string ``run_nonce`` shape the review
gate schema (``ops/review_mint/compose.py``) carries.
A re-dispatch under the same ``provision_key`` re-opens the existing sidecar
and keeps its first token, so the token separates dispatches by key, not attempts.

invariant: ``read_token`` and ``read_fresh_verdict`` have no in-repo caller;
the verdict-reading consumer lives outside this repo and is not yet
named here (speculative until a caller lands).
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Optional

TOKEN_KEY = "freshness_token"
VERDICT_KEY = "verdict"

_TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")


class StaleSidecarError(ValueError):
    """The sidecar's token is absent or differs from the caller's expected token."""


def issue_token() -> str:
    """A fresh token. Call only from ``provision_report``."""
    return secrets.token_hex(8)


def token_line(token: str) -> str:
    """The frontmatter line that stamps ``token``."""
    if not _TOKEN_RE.match(token):
        raise ValueError(f"malformed freshness token: {token!r}")
    return f"{TOKEN_KEY}: {token}\n"


def _frontmatter_value(text: str, key: str) -> Optional[str]:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 3)
    if end == -1:
        return None
    prefix = f"{key}:"
    for line in text[4:end + 1].split("\n"):
        if line.startswith(prefix):
            return line[len(prefix):].strip().strip("'\"")
    return None


def read_token(path: "str | Path") -> Optional[str]:
    """The token stamped in the sidecar's frontmatter, or ``None``."""
    return _frontmatter_value(Path(path).read_text(encoding="utf-8"), TOKEN_KEY)


def read_fresh_verdict(path: "str | Path", expected_token: str) -> Optional[str]:
    """The sidecar's ``verdict:`` value, only if its token equals ``expected_token``.

    Raises ``StaleSidecarError`` when the token is missing or differs (a prior
    run's sidecar). An empty ``expected_token`` is refused, never matched.
    """
    text = Path(path).read_text(encoding="utf-8")
    found = _frontmatter_value(text, TOKEN_KEY)
    try:
        match = bool(expected_token) and found is not None and secrets.compare_digest(found, expected_token)
    except TypeError:
        match = False
    if not match:
        raise StaleSidecarError(f"sidecar {path} carries no token matching this dispatch")
    return _frontmatter_value(text, VERDICT_KEY)
