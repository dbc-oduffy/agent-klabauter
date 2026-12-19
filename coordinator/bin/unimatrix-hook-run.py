#!/usr/bin/env python3
"""In-process runner for installed Codex hook bodies: runs the body, writes a redacted receipt on a nonzero exit.

CLI: unimatrix-hook-run.py --event E --source S -- BODY [ARGS...]
The body's exit code and any uncaught exception pass through unchanged; a receipt-write failure costs one stderr line.
Limit: a nonzero exit is the only trigger; a timeout kill, signal or os._exit leaves no receipt.
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback
from pathlib import Path

VERSION_ENV_KEYS = ("CODEX_CLI_VERSION", "CODEX_VERSION")


class _Tee:
    """Forwards writes to the real stderr and keeps the last `limit` bytes."""

    def __init__(self, inner, limit: int) -> None:
        self._inner = inner
        self._limit = limit
        self.tail = b""

    def write(self, data) -> int:
        try:
            raw = data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data)
            self.tail = (self.tail + raw)[-self._limit:]
        except Exception:
            pass
        return self._inner.write(data)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def _exit_code(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def _engine_revision(script_file: str) -> str:
    try:
        from _unimatrix.hook_roots import hook_engine_root
        stamp = hook_engine_root(script_file) / "coordinator_core" / "_engine_stamp"
        return stamp.read_text(encoding="utf-8").strip() or "unknown"
    except Exception:
        return "unknown"


def _host() -> str:
    try:
        from _unimatrix.paths import local_box
        return local_box()
    except Exception:
        return "unknown"


def _cli_version() -> str:
    for key in VERSION_ENV_KEYS:
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return "unknown"


def _whole_chars(raw: bytes) -> bytes:
    """`raw` without leading UTF-8 continuation bytes, so a byte-sliced tail never decodes to extra U+FFFD."""
    start = 0
    while start < len(raw) and start < 3 and 0x80 <= raw[start] <= 0xBF:
        start += 1
    return raw[start:]


def _record(event: str, source: str, body: str, exit_code: int, tail: bytes) -> None:
    from _unimatrix import hook_receipt
    from _unimatrix.hook_roots import hook_settings_home

    receipt_root = hook_receipt.receipt_dir(hook_settings_home(__file__))
    hook_receipt.write_receipt(
        receipt_root,
        host=_host(),
        cli="codex",
        cli_version=_cli_version(),
        engine_revision=_engine_revision(__file__),
        hook_source=source,
        event=event,
        executable=body,
        exit_code=exit_code,
        stderr_tail=_whole_chars(tail[-hook_receipt.STDERR_TAIL_BYTES:]).decode("utf-8", "replace"),
    )


def _parse(argv: list) -> tuple | None:
    if "--" not in argv:
        return None
    split = argv.index("--")
    head, rest = argv[:split], argv[split + 1:]
    opts = {"--event": "unknown", "--source": "user"}
    i = 0
    while i < len(head):
        if head[i] in opts and i + 1 < len(head):
            opts[head[i]] = head[i + 1]
            i += 2
        else:
            i += 1
    if not rest:
        return None
    return opts["--event"], opts["--source"], rest[0], rest[1:]


def main(argv: list) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    parsed = _parse(argv)
    if parsed is None:
        print("unimatrix-hook-run: usage: --event E --source S -- BODY [ARGS...]", file=sys.stderr)
        return 2
    event, source, body, args = parsed
    real_stderr = sys.stderr
    tee = _Tee(real_stderr, 1 << 16)
    sys.stderr = tee
    sys.argv = [body, *args]
    failure = None
    code = 0
    try:
        runpy.run_path(body, run_name="__main__")
    except SystemExit as exc:
        code = _exit_code(exc)
        if exc.code is not None and not isinstance(exc.code, int):
            tee.tail = (tee.tail + (str(exc.code) + "\n").encode("utf-8", "replace"))[-tee._limit:]
        failure = exc
    except BaseException as exc:
        code = 1
        tee.tail = (tee.tail + traceback.format_exc().encode("utf-8", "replace"))[-tee._limit:]
        failure = exc
    finally:
        sys.stderr = real_stderr
    if code != 0:
        try:
            _record(event, source, body, code, tee.tail)
        except Exception as exc:
            print(f"unimatrix-hook-run: receipt not written: {type(exc).__name__}", file=sys.stderr)
    if code != 0:
        print(f"hook {Path(body).name} (event {event}) failed with exit code {code}", file=sys.stderr)
    if failure is not None:
        raise failure
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
