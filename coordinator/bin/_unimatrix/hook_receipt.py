"""Failure receipts for installed Codex hooks: redaction, an atomic bounded store, and the pinned layout.

A receipt is one JSON file under <settings_home>/hook-receipts/codex/. Stdlib only; the secret-name rule
mirrors coordinator_core.env_redact.is_secret_name without importing it.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

RECEIPT_SUBDIR = "hook-receipts/codex"
RECEIPT_CAP = 50
STDERR_TAIL_BYTES = 4096
REDACTED = "[REDACTED]"

_TOKEN_PATTERNS = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{30,})"
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{8,}")
_VALUE = r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s\"']+)"
_ASSIGNED = re.compile(r"(?<![\w.-])(?P<name>--?[A-Za-z][\w.-]*|[A-Za-z_][\w.-]*)(?P<sep>[\"']?\s*[=:]\s*)" + _VALUE)
_FLAGGED = re.compile(r"(?<![\w.-])(?P<name>--?[A-Za-z][\w.-]*)(?P<sep>\s+)(?!-)" + _VALUE)
_SECRET_EXACT = {"TOKEN", "KEY", "APIKEY", "PASSWD", "AUTH", "PASSPHRASE"}


def _is_secret_name(name: str) -> bool:
    """Mirrors coordinator_core.env_redact.is_secret_name, plus bare token/key/apikey/passwd/auth names."""
    upper = name.lstrip("-").replace("-", "_").replace(".", "_").upper()
    if upper in _SECRET_EXACT:
        return True
    return upper.endswith(("_KEY", "_TOKEN", "APIKEY")) or any(w in upper for w in ("SECRET", "PASSWORD", "CREDENTIAL"))


def redact(text: str) -> str:
    """`text` with token-shaped strings, bearer credentials and values of secret-named assignments or dash flags replaced by [REDACTED]."""
    if not isinstance(text, str):
        return text

    def named(match: "re.Match[str]") -> str:
        if _is_secret_name(match.group("name")):
            return f"{match.group('name')}{match.group('sep')}{REDACTED}"
        return match.group(0)

    out = _ASSIGNED.sub(named, text)
    out = _FLAGGED.sub(named, out)
    out = _BEARER.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    return _TOKEN_PATTERNS.sub(REDACTED, out)


def receipt_dir(settings_home) -> Path:
    """<settings_home>/hook-receipts/codex."""
    return Path(settings_home).joinpath(*RECEIPT_SUBDIR.split("/"))


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


def _safe_event(event) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(event or "unknown"))
    return cleaned[:48] or "unknown"


def write_receipt(directory, **fields) -> Path:
    """Write one redacted receipt JSON atomically into `directory` and prune the oldest past RECEIPT_CAP; returns its path.

    The name is `<UTC yyyymmddTHHMMSSZ>-<event>-<pid>.json`; `ts` defaults to the same instant."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for private in (directory, directory.parent) if directory.parent.name == "hook-receipts" else (directory,):
        os.chmod(private, 0o700)
    now = time.gmtime()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", now)
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", now)}
    record.update({k: _redact_value(v) for k, v in fields.items()})
    name = f"{stamp}-{_safe_event(fields.get('event'))}-{os.getpid()}.json"
    final = directory / name
    seq = 1
    while final.exists():
        name = f"{stamp}-{_safe_event(fields.get('event'))}-{os.getpid()}-{seq}.json"
        final = directory / name
        seq += 1
    tmp = directory / f".{name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, indent=2, sort_keys=True))
    os.chmod(tmp, 0o600)
    os.replace(tmp, final)
    _prune(directory)
    return final


def _prune(directory: Path) -> None:
    try:
        files = sorted(p for p in directory.iterdir() if p.suffix == ".json" and not p.name.startswith("."))
    except OSError:
        return
    for stale in files[: max(0, len(files) - RECEIPT_CAP)]:
        try:
            stale.unlink()
        except OSError:
            print(f"hook_receipt: could not prune {stale.name}", file=sys.stderr)
