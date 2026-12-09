"""Relay-argv verification: a composed params payload describes itself so the engine can refuse a relay whose agent retyped the params-file path or the inline JSON."""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

RELAY_ARGV_MISMATCH = "relay-argv-mismatch"
EXPECT_KEY = "_relay_expect"

_DRIVE_RE = re.compile(r"^([A-Za-z]):/")


def _js_number(value: int | float) -> str:
    """Format a number as ECMAScript Number-to-string does (JSON.stringify form)."""
    f = float(value)
    if not math.isfinite(f):
        return "null"
    if f == 0:
        return "0"
    sign = "-" if f < 0 else ""
    _, digit_tuple, exp = Decimal(repr(abs(f))).as_tuple()
    digits = "".join(map(str, digit_tuple)).rstrip("0") or "0"
    k = len(digits)
    n = len("".join(map(str, digit_tuple))) + exp
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mant = digits[0] + ("." + digits[1:] if k > 1 else "")
        body = f"{mant}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + body


def _canon(value: Any) -> str:
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: kv[0])
        return "{" + ",".join(json.dumps(k, ensure_ascii=True) + ":" + _canon(v) for k, v in items) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_canon(v) for v in value) + "]"
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    return _js_number(value)


def canonical_sha256(params: dict[str, Any]) -> str:
    """Return the sha256 hex of params minus EXPECT_KEY in canonical JSON form.

    Non-JSON values are stringified first, so a writer that dumps with
    default=str and a reader that parses the file hash identically. Numbers
    print as JavaScript prints them (2.5e-7, 1 for 1.0, doubles past 2**53),
    so the chain-emit hash in deferred_emit_script.py agrees.
    """
    normalised = json.loads(json.dumps(params, default=str))
    if isinstance(normalised, dict):
        normalised.pop(EXPECT_KEY, None)
    return hashlib.sha256(_canon(normalised).encode("ascii")).hexdigest()


def expect_block(params: dict[str, Any], params_file: str | None = None) -> dict[str, Any]:
    """Return a copy of params carrying EXPECT_KEY {params_sha256, params_file?}."""
    out = {k: v for k, v in params.items() if k != EXPECT_KEY}
    block: dict[str, Any] = {"params_sha256": canonical_sha256(out)}
    if params_file is not None:
        block["params_file"] = params_file
    out[EXPECT_KEY] = block
    return out


def normalise_path(path: str, cwd: str | Path) -> str:
    """Resolve path against cwd to a posix string with the drive letter lower-cased."""
    text = str(path).replace("\\", "/")
    text = _DRIVE_RE.sub(lambda m: m.group(1).lower() + ":/", text)
    resolved = Path(cwd, text).resolve().as_posix()
    return _DRIVE_RE.sub(lambda m: m.group(1).lower() + ":/", resolved)


def verify(params: dict[str, Any], received_path: str | None, cwd: str | Path) -> str | None:
    """Return None when the received argv matches the expect block, else a mismatch message.

    A params dict without EXPECT_KEY is not verified (legacy callers). With
    received_path None (inline JSON) only the sha is checked; an expected
    params_file with no received path is a mismatch.
    """
    block = params.get(EXPECT_KEY)
    if not isinstance(block, dict):
        return None
    expected_file = block.get("params_file")
    if expected_file is not None:
        if received_path is None:
            return f"{RELAY_ARGV_MISMATCH}: expected {expected_file}, received inline JSON (no params file)"
        expected_norm = normalise_path(expected_file, cwd)
        received_norm = normalise_path(received_path, cwd)
        if expected_norm != received_norm:
            return f"{RELAY_ARGV_MISMATCH}: expected {expected_norm}, received {received_norm}"
    expected_sha = block.get("params_sha256")
    if expected_sha is not None:
        actual = canonical_sha256(params)
        if actual != expected_sha:
            return f"{RELAY_ARGV_MISMATCH}: expected params_sha256 {expected_sha}, received {actual}"
    return None


def missing_message(received: str, expected: str | None) -> str:
    """Return the ENOENT message naming both the received and expected params-file paths."""
    exp = expected if expected else "unknown"
    return (
        f"{RELAY_ARGV_MISMATCH}: params file not found; "
        f"expected: {exp}, received: {received}"
    )
