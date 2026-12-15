"""Named repo paths pinned to git blob SHAs: an emit refuses when the working-tree bytes are not the reviewed blob."""

from __future__ import annotations

import hashlib
import io
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional

from coordinator_core.git import call_io_scope, checkin_attrs
from coordinator_core.git.commit import IndexFormUndecided, _text_pin_checkin
from coordinator_core.git.content_hash import (
    _attributes_pattern_matches,
    _autocrlf_checkin_normalize,
    _read_config_core_autocrlf,
    _system_gitconfig_paths,
)
from coordinator_core.git.git_dir import resolve_git_common_dir

MIN_SHA_LEN = 7
_HEX = frozenset("0123456789abcdef")
_CAPTURED: ContextVar[Mapping[Path, bytes] | None] = ContextVar("emit_blob_pins", default=None)


@contextmanager
def bind_blob_reads(captured: Mapping[Path, bytes]):
    """Serve the validated inputs to the readers in this emission."""
    token = _CAPTURED.set(captured)
    try:
        yield
    finally:
        _CAPTURED.reset(token)


def captured_bytes(path: Path) -> bytes | None:
    """Return the validated bytes of a named input in the current emission."""
    captured = _CAPTURED.get()
    return captured.get(Path(os.path.abspath(path))) if captured else None


def read_input_bytes(path: Path) -> bytes:
    """Read a named emission input, using its capture when pinned."""
    data = captured_bytes(path)
    return path.read_bytes() if data is None else data


def read_input_text(path: Path, *, errors: str = "strict") -> str:
    """Decode an emission input with the usual UTF-8 universal newline semantics."""
    data = captured_bytes(path)
    if data is None:
        return path.read_text(encoding="utf-8", errors=errors)
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors=errors) as stream:
        return stream.read()


class BlobPinMismatchError(ValueError):
    """A pin is malformed, names an unsafe or missing path, or the working-tree blob differs from the pinned SHA."""


def _safe_rel(rel: object) -> Optional[PurePosixPath]:
    if not (isinstance(rel, str) and rel.strip()) or "\0" in rel:
        return None
    path = PurePosixPath(rel.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in rel:
        return None
    return path


def _valid_sha(sha: object) -> Optional[str]:
    if not isinstance(sha, str):
        return None
    low = sha.strip().lower()
    if MIN_SHA_LEN <= len(low) <= 40 and set(low) <= _HEX:
        return low
    return None


def git_blob_sha(data: bytes) -> str:
    """The SHA-1 git assigns a blob holding exactly `data`."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parse_blob_pins(items: list[str]) -> dict[str, str]:
    """Parse `PATH=SHA` items into `{posix_rel_path: lowercase_sha}`. Raises BlobPinMismatchError on a malformed item, an unsafe path (absolute, `..`, drive-lettered), or a SHA that is not 7-40 hex characters."""
    pins: dict[str, str] = {}
    for item in items:
        path_part, sep, sha_part = str(item).rpartition("=")
        if not sep:
            raise BlobPinMismatchError(f"blob pin {item!r} is not PATH=SHA")
        safe = _safe_rel(path_part)
        if safe is None:
            raise BlobPinMismatchError(f"blob pin {item!r} names an unsafe path {path_part!r}")
        sha = _valid_sha(sha_part)
        if sha is None:
            raise BlobPinMismatchError(
                f"blob pin for {safe.as_posix()}: pinned SHA {sha_part!r} is not {MIN_SHA_LEN}-40 hex characters"
            )
        held = pins.get(safe.as_posix())
        if held is not None and held != sha:
            raise BlobPinMismatchError(f"blob pin for {safe.as_posix()} given twice with different SHAs")
        pins[safe.as_posix()] = sha
    return pins


def _autocrlf_setting(root: Path) -> str:
    if os.environ.get("GIT_CONFIG_NOSYSTEM"):
        system = ()
    elif override := os.environ.get("GIT_CONFIG_SYSTEM"):
        system = (Path(override),)
    else:
        system = _system_gitconfig_paths()
    if override := os.environ.get("GIT_CONFIG_GLOBAL"):
        global_config = (Path(override),)
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        global_config = (xdg / "git" / "config", Path.home() / ".gitconfig")
    setting = "false"
    for path in (*system, *global_config, resolve_git_common_dir(root) / "config"):
        found = _read_config_core_autocrlf(path)
        if found is not None:
            setting = found
    return setting


def _checkin_form(root: Path, rel: str, data: bytes) -> bytes:
    if reason := checkin_attrs.clean_filter_may_apply(root, rel):
        raise ValueError(f"filter-driven path ({reason})")
    for candidate, relative, lines in checkin_attrs._readable_candidates(root, rel):
        for code, (pattern, *attributes) in lines:
            for attr in attributes:
                if attr == "ident" or attr.startswith(("ident=", "working-tree-encoding=")):
                    if code.startswith("[attr]") or _attributes_pattern_matches(pattern, relative):
                        raise ValueError(f"unsupported conversion {attr!r} in {candidate}")

    pin = checkin_attrs.resolve_text_pin(root, rel)
    if pin is None:
        raise ValueError("unsupported text/eol attributes")
    if b"\r\n" not in data or pin.text == checkin_attrs.TEXT_UNSET:
        return data
    if pin.text != checkin_attrs.TEXT_UNSPECIFIED or pin.eol is not None:
        form = _text_pin_checkin(root, rel, data)
        if form is None:
            raise ValueError("unsupported text/eol conversion")
        return form
    setting = call_io_scope.memo("blob-pin-autocrlf", str(root), lambda: _autocrlf_setting(root))
    if setting in ("true", "yes", "on", "1"):
        return _autocrlf_checkin_normalize(data)
    if setting in ("false", "no", "off", "0", ""):
        return data
    raise ValueError(f"unsupported core.autocrlf setting {setting!r}")


def check_blob_pins(repo_root: Path, pins: Mapping[str, str]) -> dict[Path, bytes]:
    """Validate each Git SHA prefix and return the working-tree bytes that matched."""
    root = Path(repo_root).resolve()
    captured: dict[Path, bytes] = {}
    with call_io_scope.call_io_scope():
        for rel, pinned_raw in pins.items():
            safe = _safe_rel(rel)
            if safe is None:
                raise BlobPinMismatchError(f"blob pin names an unsafe path {rel!r}")
            name = safe.as_posix()
            pinned = _valid_sha(pinned_raw)
            if pinned is None:
                raise BlobPinMismatchError(
                    f"blob pin for {name}: pinned SHA {pinned_raw!r} is not {MIN_SHA_LEN}-40 hex characters"
                )
            try:
                path = root / safe
                if path.resolve() != path or not path.is_file():
                    raise BlobPinMismatchError(
                        f"blob pin for {name}: expected a regular file within {root}"
                    )
                data = path.read_bytes()
            except (OSError, RuntimeError) as exc:
                raise BlobPinMismatchError(
                    f"blob pin for {name}: file unreadable or missing under {root} ({exc.__class__.__name__}); "
                    f"pinned {pinned}, tree unavailable"
                ) from exc
            try:
                tree_sha = git_blob_sha(_checkin_form(root, name, data))
            except (ValueError, IndexFormUndecided) as exc:
                raise BlobPinMismatchError(
                    f"blob pin for {name}: {exc}; pinned {pinned}, tree unavailable"
                ) from exc
            if not tree_sha.startswith(pinned):
                raise BlobPinMismatchError(f"blob pin mismatch for {name}: pinned {pinned}, tree {tree_sha}")
            captured[path] = data
    return captured
