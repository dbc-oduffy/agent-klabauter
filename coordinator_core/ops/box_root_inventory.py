"""box.root_inventory: what sits under the scratch, build, durable and tools roots, and what sits outside them. Reads only.

A stray is listed by name and one lstat, never opened.

Invariants: citations are never checked, so every entry reads cited; an entry reads not in use only
after its whole tree was scanned, and measured only after its walk finished without error. Symlinks
junctions and other mounts are listed, never followed, and never read not in use. The op writes nothing; a
resumed pass lives in its cursor. A resumed entry is checked again when its own folder changed; a mark added
deeper after its check is not seen. A folder named after a word this box refuses, or a checkout whose ``.git``
names one, is never walked, at any depth: its own row says ``withheld``, and an entry holding one reads
partial. A box whose refusal lists are unset or unreadable gets names only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import time
import tomllib
import zlib
from pathlib import Path
from types import ModuleType
from typing import Iterator, Optional

from coordinator_core import machine_resolver, owner_mark, run_scratch
from coordinator_core.ipc import CallerFacingValidationError, register_op

DEFAULT_BUDGET_MS = 150
MAX_BUDGET_MS = 400
CURSOR_CAP = 16 * 1024
NOTE = "Citations were not checked. This is not a delete list. Untracked pointers are not searched."
NAMES_ONLY_NOTE = (
    "Names only: this box's refusal lists (machine-local distill.refused_words, distill.refused_senders, "
    "distill.refused_repos) are %s, so no entry was opened. An empty list states that nothing is refused."
)
#: A folder that changed this recently may change again without its time stamp moving, so its check is repeated.
_SETTLE_NS = 2_000_000_000
#: Listing changes seen on one entry before it stops holding the pass open.
_CHANGES_HELD = 3
MARK_PREFIXES = ("IN-USE", "DO-NOT-DELETE")

_SCHEMA = {
    "type": "object",
    "properties": {
        "cursor": {"type": "string"},
        "budget_ms": {"type": "integer", "minimum": 1, "maximum": MAX_BUDGET_MS},
    },
    "additionalProperties": False,
}
_NEAR_CAP = CURSOR_CAP * 3 // 4
_DECODED_MAX = 4 * 1024 * 1024
_FIRST_CHECK_S = 0.05
_FIRST_WALK_S = 0.05
_MIN_SLICE_S = 0.005
_ERROR = object()
_MOUNT_POINT_TAG = 0xA0000003
#: Machine-local lists of names no sweep of this box may look into.
_CLOSED_KEYS = ("distill.refused_senders", "distill.refused_words", "distill.refused_repos")
_GIT_READ_MAX = 64 * 1024
_ROOT_KEYS = ("paths.scratch_root", "paths.build_root", "paths.durable_root")
#: Installed tools and their weights: listed, and never offered as something that can go.
_TOOLS_KEY = "paths.tools_root"
#: Keys whose folder is a documented home of its own, wherever it sits.
_HOME_KEY_RE = re.compile(r"(?:paths\.[^.]+_root|(?:stores|external_workspaces)\.[^.]+\.path)\Z")
_SCRATCH_WORDS = frozenset({"scratch", "staging", "temp", "tmp"})
_BUILD_WORDS = frozenset({"build", "builds"})
_HOME_OS_NAMES = frozenset(n.casefold() for n in (
    "Desktop", "Documents", "Downloads", "Library", "Applications", "Movies", "Music", "Pictures", "Public",
    "Videos", "Templates", "AppData", "Application Data", "Local Settings", "Contacts", "Cookies", "Favorites",
    "Links", "My Documents", "NetHood", "PrintHood", "Recent", "Saved Games", "Searches", "SendTo", "Start Menu",
    "3D Objects", "ntuser.dat", "ntuser.ini", "ntuser.pol",
))
#: Folders a cloud drive or tool installer makes in home under a fixed name.
_HOME_INSTALLED_NAMES = frozenset({"dropbox", "google drive", "iclouddrive", "go", "snap"})
_ANYWHERE_OS_NAMES = frozenset({".ds_store", ".localized", "desktop.ini", "thumbs.db"})
_WINDOWS_ROOT_OS_NAMES = frozenset(n.casefold() for n in (
    "Windows", "Program Files", "Program Files (x86)", "ProgramData", "Users", "$Recycle.Bin",
    "System Volume Information", "Recovery", "PerfLogs", "pagefile.sys", "swapfile.sys", "hiberfil.sys",
    "Documents and Settings", "$WinREAgent", "$WINDOWS.~BT", "$WINDOWS.~WS", "Config.Msi", "OneDriveTemp",
    "DumpStack.log", "DumpStack.log.tmp", "inetpub",
))
STRAYS_NOTE = "Only names were listed and nothing was opened. This is not a delete list."
_NO_OWNER_FIELDS = (
    "root", "path", "size_bytes", "size_partial", "owner_status",
    "cited", "cited_by", "cited_count", "citations_partial", "citations_checked",
)


def _is_mark_name(name: str) -> bool:
    return name.upper().startswith(MARK_PREFIXES)


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return isjunction(path)
    # external-constraint: Python 3.11 has no os.path.isjunction and reports a junction as a plain folder.
    try:
        return getattr(os.lstat(path), "st_reparse_tag", 0) == _MOUNT_POINT_TAG
    except OSError:
        return False


def _is_real_dir(child: "os.DirEntry[str]") -> bool:
    return child.is_dir(follow_symlinks=False) and not _is_junction(child.path)


class _ListsUnreadable(LookupError):
    """The box's refusal lists exist but cannot be read."""


def _closed_words(registry: dict) -> Optional[tuple[str, ...]]:
    """Lower-case words on the box's refusal lists; a folder whose name holds one is never opened.
    None when the box states no list at all."""
    if not any(key in registry for key in _CLOSED_KEYS):
        return None
    words = set()
    for key in _CLOSED_KEYS:
        value = registry.get(key, [])
        for entry in value if isinstance(value, list) else [value]:
            if not isinstance(entry, str):
                raise _ListsUnreadable(key)
            text = entry.strip()
            if text.startswith("${") and text.endswith("}"):
                text = str(registry.get(text[2:-1]) or text[2:-1].rpartition(".")[2])
            word = text.replace("\\", "/").rstrip("/").rpartition("/")[2].rpartition(":")[2].strip().lower()
            if word:
                words.add(word)
    return tuple(sorted(words))


def _refusals() -> tuple[dict, Optional[tuple[str, ...]], str]:
    """``(registry, words, state)``; ``words`` is None, and nothing may be opened, unless state is ``ok``."""
    try:
        registry = _registry()
        words = _closed_words(registry)
    except (LookupError, OSError, ValueError):
        return {}, None, "unreadable"
    return registry, words, "ok" if words is not None else "missing"


def _closed(name: str, words: tuple[str, ...]) -> bool:
    low = name.lower()
    return any(word in low for word in words)


def _closed_path(path: str, words: tuple[str, ...]) -> bool:
    """True when any segment of ``path``, as written or resolved, is refused."""
    return any(
        _closed(part, words) for form in (os.path.abspath(path), os.path.realpath(path)) for part in Path(form).parts
    )


def _read_plain(path: str, limit: int) -> Optional[bytes]:
    """The first ``limit`` bytes of a regular file; None for a link, any other kind, or a failed read."""
    try:
        # trap: opening a FIFO blocks, and a link may lead into a refused folder.
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with open(os.open(path, flags), "rb") as fh:
            return fh.read(limit) if stat.S_ISREG(os.fstat(fh.fileno()).st_mode) else None
    except (OSError, ValueError):
        return None


def _refused_checkout(directory: str, words: tuple[str, ...]) -> bool:
    """True when ``directory`` is a worktree or clone of a refused repo, whatever its own name; also when
    its ``.git`` is there and cannot be read."""
    if not words:
        return False
    marker = os.path.join(directory, ".git")
    try:
        mode = os.lstat(marker).st_mode
        if stat.S_ISDIR(mode) and not _is_junction(marker):
            marker = os.path.join(marker, "config")
            os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    text = _read_plain(marker, _GIT_READ_MAX)
    return text is None or _closed(text.decode("utf-8", "replace"), words)


def _other_device(info: os.stat_result, device: int) -> bool:
    # external-constraint: Windows directory listings carry no device number; its mounts are junctions.
    return os.name != "nt" and info.st_dev != device


def _enterable(child: "os.DirEntry[str]", device: int, words: tuple[str, ...]) -> Optional[bool]:
    """True for a folder to walk, False for anything that is no real folder, None for a folder that must stay
    shut: a refused name, or another file system mounted there."""
    if not _is_real_dir(child):
        return False
    if _closed(child.name, words) or _other_device(child.stat(follow_symlinks=False), device):
        return None
    return True


def _scan(directory: str) -> list:
    with os.scandir(directory) as it:
        return sorted(it, key=lambda e: e.name)


def _scan_allowed(directory: str, words: tuple[str, ...]) -> list:
    """``_scan``, raising PermissionError for a checkout of a refused repo."""
    children = _scan(directory)
    if any(child.name.lower() == ".git" for child in children) and _refused_checkout(directory, words):
        raise PermissionError(directory)
    return children


def _roots() -> list[dict]:
    """One ``{"keys", "path", "state"}`` per configured folder, plus one per unset key."""
    out: list[dict] = []
    by_canon: dict[str, dict] = {}
    for key, pin in (
        ("paths.scratch_root", run_scratch.SCRATCH_PIN_ENV),
        ("paths.build_root", run_scratch.BUILD_PIN_ENV),
        ("paths.durable_root", None),
        (_TOOLS_KEY, None),
    ):
        value = (os.environ.get(pin) if pin else None) or run_scratch.configured(key)
        if not value:
            out.append({"keys": [key], "path": None, "state": "unset"})
            continue
        path = os.path.expanduser(value)
        canon = os.path.normcase(os.path.realpath(path))
        if canon in by_canon:
            by_canon[canon]["keys"].append(key)
            continue
        by_canon[canon] = root = {"keys": [key], "path": path, "state": "ok"}
        out.append(root)
    return out


def _stamps(info: os.stat_result) -> tuple[int, int]:
    """``(which folder this is, when its own listing last changed)``, each short enough for the cursor."""
    born = getattr(info, "st_birthtime", None)
    if born is None and os.name == "nt":
        born = info.st_ctime
    return zlib.crc32(f"{info.st_ino}:{born}".encode("ascii")), zlib.crc32(str(info.st_mtime_ns).encode("ascii"))


def _fresh(entry: dict) -> dict:
    if entry["kind"] != "dir":
        return {}
    if entry["withheld"]:
        return {"i": entry["same"], "w": entry["changed"], "t": 1, "d": 1, "e": 1}
    return {"i": entry["same"], "w": entry["changed"], **({"y": 1} if entry["young"] else {})}


def _resumed(entry: dict, record: dict) -> dict:
    """``record`` for the entry as it is now: a new one when the folder was replaced, and one owing its
    in-use check again when the folder's own listing changed, or was too new to tell (``y``) when last read.
    A folder that keeps changing (``c``) is still checked, as ``t`` = 3, but no longer holds the pass open."""
    if entry["kind"] != "dir" or entry["withheld"] or record.get("i") != entry["same"]:
        return _fresh(entry)
    changed = record.get("w") != entry["changed"]
    if changed:
        record["w"] = entry["changed"]
        record["c"] = min(record.get("c", 0) + 1, _CHANGES_HELD)
    if changed or record.pop("y", None):
        record.pop("t", None)
        if record.get("c", 0) >= _CHANGES_HELD:
            record["t"] = 3
    if entry["young"]:
        record["y"] = 1
    return record


def _enumerate(roots: list[dict], words: Optional[tuple[str, ...]]) -> list[dict]:
    """Every direct child of every readable root; a root that is not listed records why. A child
    whose stat fails is listed with kind ``unknown``; without ``words`` every child is withheld."""
    entries: list[dict] = []
    for index, root in enumerate(roots):
        if root["path"] is None:
            continue
        if words is not None and _closed_path(root["path"], words):
            root["state"] = "refused"
            continue
        try:
            device = os.stat(root["path"]).st_dev
            children = _scan_allowed(root["path"], words or ())
        except FileNotFoundError:
            root["state"] = "missing"
            continue
        except OSError:
            root["state"] = "unreadable"
            continue
        for child in children:
            now = time.time_ns()
            try:
                info = child.stat(follow_symlinks=False)
                if child.is_symlink():
                    kind = "symlink"
                elif _is_junction(child.path):
                    kind = "junction"
                elif stat.S_ISDIR(info.st_mode):
                    kind = "mount" if _other_device(info, device) else "dir"
                elif stat.S_ISREG(info.st_mode):
                    kind = "file"
                else:
                    kind = "other"
                size, mtime = info.st_size, info.st_mtime
                same, changed = _stamps(info)
                young = abs(now - info.st_mtime_ns) < _SETTLE_NS
            except OSError:
                kind, size, mtime, same, changed = "unknown", 0, None, 0, 0
                young = False
            path = os.path.join(root["path"], child.name)
            withheld = words is None or _closed(child.name, words) or (kind == "dir" and _refused_checkout(path, words))
            entries.append({
                "root": index, "name": child.name, "path": path,
                "kind": kind, "size": size, "mtime": mtime, "same": same, "changed": changed, "young": young,
                "withheld": withheld,
            })
    return entries


def _two_level(path: str, deadline: float, words: tuple[str, ...]) -> tuple[Optional[str], bool, bool]:
    """``(mark, errored, finished)`` over the entry's own folder and the two folder levels below it."""
    level: list[tuple[tuple[str, ...], str]] = [((), path)]
    errored = False
    try:
        device = os.stat(path).st_dev
    except OSError:
        return None, True, True
    for depth in range(3):
        below: list[tuple[tuple[str, ...], str]] = []
        for parts, directory in level:
            if time.monotonic() >= deadline:
                return None, errored, False
            try:
                for child in _scan_allowed(directory, words):
                    enter = _enterable(child, device, words)
                    if enter is None:
                        errored = True
                    elif enter:
                        if depth < 2:
                            below.append(((*parts, child.name), child.path))
                    elif _is_mark_name(child.name):
                        return "/".join((*parts, child.name)), errored, True
            except OSError:
                errored = True
        level = below
    return None, errored, True


def _tree(
    base: str, parts: tuple[str, ...], after: tuple[str, ...], words: tuple[str, ...], device: int
) -> Iterator[tuple]:
    """``(parts, child)`` for every file, and every folder once its contents are done, past ``after``;
    ``(parts, _ERROR)`` for a folder that cannot or must not be listed."""
    try:
        children = _scan_allowed(os.path.join(base, *parts), words)
    except OSError:
        yield parts, _ERROR
        return
    depth = len(parts)
    floor = after[depth] if len(after) > depth else None
    for child in children:
        name = child.name
        if floor is not None and name < floor:
            continue
        done_through = name == floor and len(after) == depth + 1
        if done_through:
            continue
        sub = (*parts, name)
        try:
            enter = _enterable(child, device, words)
        except OSError:
            enter = None
        if enter is None:
            yield sub, _ERROR
            continue
        if enter:
            yield from _tree(base, sub, after if name == floor else (), words, device)
        yield sub, child


def _walk_size(path: str, record: dict, deadline: float, words: tuple[str, ...], min_work_s: float = 0.0) -> None:
    """Advance one entry's size walk, at least one item however late the deadline, and for at least
    ``min_work_s`` from the first item."""
    total = record.get("s", 0)
    try:
        device = os.stat(path).st_dev
    except OSError:
        record.update({"e": 1, "d": 1})
        return
    for parts, child in _tree(path, (), tuple(record.get("p") or ()), words, device):
        # trap: listing a large folder can outlast the deadline, so the minimum starts after it.
        if min_work_s:
            deadline = max(deadline, time.monotonic() + min_work_s)
            min_work_s = 0.0
        if child is _ERROR:
            record["e"] = 1
            continue
        try:
            if not _is_real_dir(child):
                total += child.stat(follow_symlinks=False).st_size
                if "m" not in record and _is_mark_name(child.name):
                    record["m"] = "/".join(parts)
        except OSError:
            record["e"] = 1
        record["p"] = list(parts)
        if time.monotonic() >= deadline:
            record["s"] = total
            return
    record.pop("p", None)
    record["s"] = total
    record["d"] = 1


def _mark_reason(entry: dict, mark_rel: str, words: Optional[tuple[str, ...]]) -> str:
    """The mark's first line. Every folder on the way is checked again: ``mark_rel`` may come from a cursor."""
    parts = mark_rel.split("/") if mark_rel else []
    if entry["withheld"] or words is None or any(_closed(part, words) for part in parts):
        return "withheld"
    path = entry["path"]
    try:
        device = os.lstat(path).st_dev
        for part in parts[:-1]:
            path = os.path.join(path, part)
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode) or _is_junction(path) or _other_device(info, device):
                return "unreadable"
            if _refused_checkout(path, words):
                return "withheld"
    except OSError:
        return "unreadable"
    data = _read_plain(os.path.join(path, parts[-1]) if parts else path, 512)
    if data is None:
        return "unreadable"
    lines = data.decode("utf-8-sig", "replace").splitlines()
    return lines[0].strip() if lines else ""


def _fingerprint(roots: list[dict], names_only: bool) -> str:
    shape = [names_only, *([r["keys"], r["path"]] for r in roots)]
    return hashlib.sha256(json.dumps(shape).encode("utf-8")).hexdigest()[:16]


def _pack(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii")


def _encode(fingerprint: str, kept: list[tuple]) -> str:
    """``kept`` is ``(entry, record)`` pairs. Over the cap, whole entries are dropped (unfinished
    walks are kept longest); a dropped entry reads partial on every later page and counts in ``size_unfinished``."""

    def build(pairs: list[tuple]) -> str:
        return _pack({"v": 2, "k": fingerprint, "n": [[e["root"], e["name"], rec] for e, rec in pairs]})

    out = build(kept)
    if len(out) <= CURSOR_CAP:
        return out
    ranked = sorted(range(len(kept)), key=lambda i: "p" not in kept[i][1])
    low, high, best = 0, len(kept), build([])
    while low < high:
        mid = (low + high + 1) // 2
        candidate = build([kept[i] for i in sorted(ranked[:mid])])
        if len(candidate) <= CURSOR_CAP:
            low, best = mid, candidate
        else:
            high = mid - 1
    return best


def _refuse(why: str) -> CallerFacingValidationError:
    return CallerFacingValidationError(f"box.root_inventory: {why}; start again without a cursor")


def _is_mark_path(rel: object, flavour: ModuleType = os.path) -> bool:
    """True for a relative path whose last part is a mark name and whose every part is one plain name."""
    if not isinstance(rel, str):
        return False
    parts = rel.split("/")
    seps = {flavour.sep, flavour.altsep, "\0"} | ({":"} if flavour.sep == "\\" else set())
    plain = all(part not in ("", ".", "..") and not any(sep and sep in part for sep in seps) for part in parts)
    return plain and _is_mark_name(parts[-1])


def _decode(cursor: str, fingerprint: str) -> dict:
    if len(cursor) > CURSOR_CAP:
        raise _refuse("cursor is malformed")
    try:
        inflate = zlib.decompressobj()
        raw = inflate.decompress(base64.b64decode(cursor.encode("ascii"), b"-_", validate=True), _DECODED_MAX)
        if not inflate.eof:
            raise ValueError("truncated")
        payload = json.loads(raw)
        if payload["v"] != 2:
            raise ValueError("version")
        found = payload["k"]
        for root_index, name, record in payload["n"]:
            if not (isinstance(root_index, int) and isinstance(name, str) and isinstance(record, dict)):
                raise ValueError("entry")
            if not (isinstance(record.get("s", 0), int) and isinstance(record.get("c", 0), int)):
                raise ValueError("record")
            if "m" in record and not _is_mark_path(record["m"]):
                raise ValueError("mark path")
            if not all(isinstance(part, str) for part in record.get("p", [])):
                raise ValueError("position")
    except (ValueError, KeyError, TypeError, AttributeError, zlib.error, binascii.Error, RecursionError):
        raise _refuse("cursor is malformed") from None
    if found != fingerprint:
        raise _refuse("the roots changed since the cursor was issued")
    return payload


def _read_toml(path: Path) -> dict:
    """One machine-local file parsed, ``{}`` only when it is missing; any other failure raises."""
    try:
        return tomllib.loads(machine_resolver.read_bytes_shared(path).decode("utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return {}


def _layer(path: Path) -> dict:
    """One machine-local file flattened, ``{}`` only when it is missing; any other failure raises."""
    data = _read_toml(path)
    if path.name.startswith("distill"):
        return machine_resolver._flatten_concern("distill", data)
    return machine_resolver._flatten(data)


def _registry() -> dict:
    """Every machine-local key; a refusal list holds the entries of every layer that states it."""
    merged: dict = {}
    refused: dict[str, list] = {}
    for reg_dir in reversed(machine_resolver.registry_dirs_checked()):
        for name in ("distill.toml", "distill.local.toml", "registry.toml", "registry.local.toml"):
            flat = _layer(reg_dir / name)
            for key in _CLOSED_KEYS:
                if key in flat:
                    refused.setdefault(key, []).extend(flat[key] if isinstance(flat[key], list) else [flat[key]])
                elif any(k.startswith(key + ".") for k in flat):
                    raise _ListsUnreadable(key)
            merged.update(flat)
    return {**merged, **refused}


def _registered_repos(registry: dict) -> dict[str, str]:
    """``repos.<name>`` keys with a non-empty value."""
    return {
        k: v for k, v in registry.items()
        if k.startswith("repos.") and k.count(".") == 1 and isinstance(v, str) and v
    }


def _repo_named(name: str, repos: dict) -> Optional[str]:
    wanted = os.path.normcase(name)
    for key, value in sorted(repos.items()):
        if os.path.normcase(os.path.basename(os.path.normpath(value))) == wanted:
            return key[len("repos."):]
    short = "repos." + name
    return name if short in repos else None


def _settings() -> tuple[dict, list[str]]:
    """``(every machine-local key, names of files that could not be read)``, concern files included."""
    merged: dict = {}
    unread: set[str] = set()

    def read(path: Path) -> dict:
        try:
            return _read_toml(path)
        except (OSError, ValueError):
            unread.add(path.name)
            return {}

    for reg_dir in reversed(machine_resolver.registry_dirs_checked()):
        base, local = read(reg_dir / "registry.toml"), read(reg_dir / "registry.local.toml")
        merged.update(machine_resolver._flatten(base))
        merged.update(machine_resolver._flatten(local))
        named = base.get("concerns", [])
        concerns = [str(c) for c in named] if isinstance(named, list) else []
        for concern in dict.fromkeys([*concerns, "distill"]):
            for name in (f"{concern}.toml", f"{concern}.local.toml"):
                merged.update(machine_resolver._flatten_concern(concern, read(reg_dir / name)))
    return merged, sorted(unread)


def _home() -> Path:
    return Path.home()


def _drive_roots(path: str, flavour: ModuleType = os.path) -> list[str]:
    """The drive root of ``path``; on POSIX also the volume folder it sits under."""
    if flavour.sep == "\\":
        drive = flavour.splitdrive(path)[0]
        return [drive + "\\"] if drive else []
    parts = [p for p in path.split("/") if p]
    roots = ["/"]
    depth = {"Volumes": 2, "mnt": 2, "media": 3}.get(parts[0] if parts else "")
    if depth and len(parts) >= depth:
        roots.append("/" + "/".join(parts[:depth]))
    return roots


def _exempt_homes() -> list[str]:
    """The settings home, general-work root and Group EM homes; an unreadable one is left out."""

    def settings_root() -> Optional[str]:
        from coordinator_core._settings_home import settings_home

        return str(settings_home())

    def general_work() -> Optional[str]:
        from coordinator_core.session import general_work_scope

        return general_work_scope.general_work_root()

    def gem_holder_root() -> Optional[str]:
        from coordinator_core.group_em import gem_home

        return gem_home.gem_root()

    def gem_home_dir() -> Optional[str]:
        from coordinator_core.group_em import gem_home

        return str(gem_home.resolve_home())

    found = []
    for resolve in (settings_root, general_work, gem_holder_root, gem_home_dir):
        try:
            value = resolve()
        except Exception:  # noqa: BLE001 -- an exemption that cannot be read exempts nothing
            continue
        if value:
            found.append(value)
    return found


def _canon(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _within(child: str, parent: str) -> bool:
    """True when canonical ``child`` is ``parent`` or lies in it."""
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _expanded_path(value: object, settings: dict, seen: tuple = ()) -> Optional[str]:
    """``value`` with ``~`` and a leading ``${key}`` expanded, when that is an absolute path; else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    ref = machine_resolver._KEYREF_RE.match(text)
    if ref:
        key, tail = ref.group(1), ref.group(2)
        if key in seen or len(seen) >= machine_resolver._KEYREF_MAX_DEPTH:
            return None
        base = _expanded_path(settings.get(key), settings, (*seen, key))
        if base is None:
            return None
        text = base.rstrip("/\\") + "/" + tail.lstrip("/\\") if tail else base
    elif text == "~" or text.startswith(("~/", "~\\")):
        text = str(_home()) + text[1:]
    return os.path.normpath(text) if os.path.isabs(text) else None


def _setting_paths(settings: dict) -> list[tuple[str, str]]:
    """``(key, path)`` for every setting, and every string of a list setting, that is an absolute path."""
    out = []
    for key in sorted(settings):
        value = settings[key]
        for item in value if isinstance(value, list) else [value]:
            path = _expanded_path(item, settings)
            if path is not None:
                out.append((key, path))
    return out


def _off_root_settings(paths: list[tuple[str, str]], homes: list[str]) -> list[dict]:
    """Scratch, staging, build and temp settings whose path is in no documented root or registered repo."""
    out = []
    for key, path in paths:
        words = set(key.lower().replace("_", ".").split("."))
        if _HOME_KEY_RE.match(key) or not words & (_SCRATCH_WORDS | _BUILD_WORDS):
            continue
        canon = _canon(path)
        if any(_within(canon, home) for home in homes):
            continue
        build = words & _BUILD_WORDS and not words & _SCRATCH_WORDS
        out.append({"key": key, "value": path, "expected_key": _ROOT_KEYS[1 if build else 0]})
    return out


def _is_os_entry(name: str, place: str, where: str, uid: int, flavour: ModuleType = os.path) -> bool:
    """True for a folder or file the operating system itself keeps at ``place``."""
    low = name.casefold()
    if low in _ANYWHERE_OS_NAMES:
        return True
    if where == "home":
        return low in _HOME_OS_NAMES or low in _HOME_INSTALLED_NAMES or low.startswith(("ntuser.dat", "onedrive"))
    if flavour.sep == "\\":
        return flavour.splitdrive(place)[1] in ("\\", "/") and low in _WINDOWS_ROOT_OS_NAMES
    if where == "drive_root" and place != "/":  # what macOS and Linux keep on a mounted volume
        return low.startswith(".") or low == "lost+found"
    return place == "/" and uid == 0


def _places(roots: list[dict]) -> list[tuple[str, str]]:
    """``(where, path)`` for the home folder, each root's parent and each drive root, once each."""
    configured = [os.path.abspath(r["path"]) for r in roots if r["path"] is not None]
    found = [("home", str(_home()))]
    found += [("roots_parent", os.path.dirname(path)) for path in configured]
    found += [("drive_root", drive) for path in configured for drive in _drive_roots(os.path.realpath(path))]
    once: dict[str, tuple[str, str]] = {}
    for where, path in found:
        once.setdefault(_canon(path), (where, path))
    return list(once.values())


def _probable_maker(
    canon: str, name: str, setting_canons: list[tuple[str, str]], repos: dict
) -> tuple[Optional[str], str]:
    for match in (lambda path: path == canon, lambda path: _within(path, canon)):
        for key, path in setting_canons:
            if match(path):
                return key, "setting"
    wanted = name.lower().replace("_", "-")
    named = [
        key for key in sorted(repos)
        if wanted.startswith(key[len("repos."):].lower().replace("_", "-"))
    ]
    if named:
        return max(named, key=len), "name"
    return None, "unknown"


def _stray_kind(child: "os.DirEntry[str]", info: os.stat_result, device: int) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if _is_junction(child.path):
        return "junction"
    if stat.S_ISDIR(info.st_mode):
        return "mount" if _other_device(info, device) else "dir"
    return "file" if stat.S_ISREG(info.st_mode) else "other"


def _strays(
    roots: list[dict], words: Optional[tuple[str, ...]], repos: dict, settings: dict, readable: bool
) -> dict:
    """Entries of each place that nobody accounts for. One listing per place, one lstat per entry."""
    documented = [_canon(r["path"]) for r in roots if r["path"] is not None]
    owned = [_canon(path) for value in repos.values() if (path := _expanded_path(value, settings))]
    owned += [_canon(str(_home())), *(_canon(path) for path in _exempt_homes())]
    setting_canons = [(key, _canon(path)) for key, path in _setting_paths(settings)] if readable else []
    accounted = documented + owned + [path for key, path in setting_canons if _HOME_KEY_RE.match(key)]
    places: list[dict] = []
    entries: list[dict] = []
    hidden = 0
    for where, path in _places(roots):
        place = {"where": where, "path": path, "state": "ok"}
        places.append(place)
        if words is not None and _closed_path(path, words):
            place["state"] = "refused"
            continue
        try:
            device = os.stat(path).st_dev
            children = _scan_allowed(path, words or ())
        except FileNotFoundError:
            place["state"] = "missing"
            continue
        except OSError:
            place["state"] = "unreadable"
            continue
        if not readable:
            place["state"] = "settings_unreadable"
        base = _canon(path)
        for child in children:
            name = child.name
            if where == "home" and name.startswith("."):
                hidden += 1
                continue
            canon = os.path.join(base, os.path.normcase(name))
            if any(_within(a, canon) for a in accounted) or any(_within(canon, root) for root in documented):
                continue
            try:
                info = child.stat(follow_symlinks=False)
                kind, age, uid = _stray_kind(child, info, device), max(0.0, time.time() - info.st_mtime), info.st_uid
            except OSError:
                kind, age, uid = "unknown", None, -1
            if _is_os_entry(name, path, where, uid):
                continue
            maker, basis = _probable_maker(canon, name, setting_canons, repos) if readable else (None, "unknown")
            entries.append({
                "name": name, "path": os.path.join(path, name), "where": where, "kind": kind,
                "age_s": age, "probable_maker": maker, "maker_basis": basis,
            })
    return {"places": places, "entries": entries, "hidden_in_home": hidden, "note": STRAYS_NOTE}


def _outside_roots(roots: list[dict], words: Optional[tuple[str, ...]], lists: str, registry: dict) -> dict:
    """The reply keys for what sits outside the documented roots."""
    settings, unread = _settings()
    readable = lists != "unreadable" and not any(name.startswith("registry") for name in unread)
    repos = _registered_repos({**settings, **registry})
    documented = [_canon(r["path"]) for r in roots if r["path"] is not None]
    homes = documented + [_canon(p) for v in repos.values() if (p := _expanded_path(v, settings))]
    return {
        "strays": _strays(roots, words, repos, settings, readable),
        "off_root_settings": _off_root_settings(_setting_paths(settings), homes),
        "settings_unread": unread,
    }


def _owner(
    entry: dict, deadline: float, words: Optional[tuple[str, ...]]
) -> tuple[Optional[dict], Optional[bool], bool]:
    """``(mark, live, present)``; ``present`` is True for a ``.owner.json`` in any shape."""
    if entry["kind"] != "dir" or entry["withheld"]:
        return None, None, False
    try:
        # trap: a linked mark may lead into a refused folder.
        if not stat.S_ISREG(os.lstat(os.path.join(entry["path"], owner_mark.MARK_FILE)).st_mode):
            return None, None, True
    except FileNotFoundError:
        return None, None, False
    except OSError:
        return None, None, True
    mark = owner_mark.read_mark(entry["path"])
    if mark is None:
        return None, None, True
    live = None
    # The liveness check reads the owning repo's records.
    shut = words is None or bool(mark.get("repo")) and _closed_path(str(mark["repo"]), words)
    if not shut and time.monotonic() < deadline:
        if mark["owner_kind"] == owner_mark.OWNER_ENGINE:
            live = owner_mark.engine_owner_state(mark)
        else:
            live = owner_mark.owner_alive(mark)
    return mark, live, True


def _status(in_use: Optional[bool], live: Optional[bool], owned: bool) -> str:
    if in_use:
        return "in_use"
    if live is True:
        return "owned"
    if in_use is None:
        return "unknown"
    if live is False:
        return "dead"
    return "unknown" if owned else "unowned"


def _check_marks(pairs: list[tuple], deadline: float, words: tuple[str, ...]) -> None:
    """The two-level in-use check over unchecked entries. The first one always runs, and one too large
    to finish is left to the size walk (``t`` = 2). Entries that keep changing (``t`` = 3) come last."""
    first = True
    for entry, record in sorted(pairs, key=lambda pair: pair[1].get("t") == 3):
        if entry["kind"] != "dir" or record.get("t") not in (None, 3):
            continue
        now = time.monotonic()
        if not first and now >= deadline:
            return
        mark, errored, finished = _two_level(
            entry["path"], max(deadline, now + _FIRST_CHECK_S) if first else deadline, words
        )
        if errored:
            record["e"] = 1
        if finished:
            record["t"] = 1
            if mark is not None:
                record["m"] = mark
        elif first:
            record["t"] = 2
        first = False


def _measure(pairs: list[tuple], deadline: float, near_cap: bool, words: tuple[str, ...]) -> None:
    pending = [(e, r) for e, r in pairs if e["kind"] == "dir" and r.get("t") and not r.get("d")]
    unchecked = any(e["kind"] == "dir" and not r.get("t") for e, r in pairs)
    if near_cap and any("p" in r for _, r in pending):
        pending = [(e, r) for e, r in pending if "p" in r]
    else:
        pending.sort(key=lambda pair: "p" in pair[1])
    for position, (entry, record) in enumerate(pending):
        now = time.monotonic()
        if now >= deadline and (position or unchecked):
            return
        slice_end = now + max((deadline - now) / (len(pending) - position), _MIN_SLICE_S)
        _walk_size(entry["path"], record, slice_end, words, 0.0 if position else _FIRST_WALK_S)


def inventory(cursor: Optional[str] = None, budget_ms: int = DEFAULT_BUDGET_MS) -> dict:
    """One page of the inventory; follow ``cursor`` until ``complete``."""
    started_cpu = time.thread_time()
    deadline = time.monotonic() + budget_ms / 1000
    roots = _roots()
    registry, words, lists = _refusals()
    fingerprint = _fingerprint(roots, words is None)
    payload = _decode(cursor, fingerprint) if cursor else None
    repos = _registered_repos(registry)
    entries = _enumerate(roots, words)

    if payload is None:
        kept = [(entry, _fresh(entry)) for entry in entries]
        new: list[tuple] = []
    else:
        listed = {(e["root"], e["name"]): e for e in entries}
        kept = []
        for root_index, name, record in payload["n"]:
            entry = listed.pop((root_index, name), None)
            if entry is not None:
                kept.append((entry, _resumed(entry, record)))
        new = [(entry, _fresh(entry)) for entry in listed.values()]

    pairs = kept + new
    # Without the lists every entry is withheld, so neither pass opens one.
    _check_marks(pairs, deadline, words or ())
    owners = {entry["path"]: _owner(entry, deadline, words) for entry, _ in pairs}
    _measure(kept, deadline, len(cursor or "") > _NEAR_CAP, words or ())

    rows: list[dict] = []
    for entry, record in sorted(pairs, key=lambda p: (p[0]["root"], p[0]["name"])):
        path, kind = entry["path"], entry["kind"]
        mark_rel = record.get("m")
        if kind == "dir":
            size = record.get("s", 0)
            size_partial = not record.get("d") or bool(record.get("e"))
            checked = record.get("t") in (1, 2) and not size_partial
            in_use = True if mark_rel is not None else False if checked else None
        elif kind == "unknown":
            size, size_partial = entry["size"], True
            in_use = True if mark_rel is not None else None
        else:
            shut = entry["withheld"] or kind == "mount"
            size, size_partial = 0 if shut else entry["size"], shut
            if _is_mark_name(entry["name"]):
                mark_rel = ""
            in_use = True if mark_rel is not None else None if shut or kind in ("symlink", "junction") else False
        mark_path = None
        if mark_rel is not None:
            mark_path = os.path.join(path, *mark_rel.split("/")) if mark_rel else path
        mark, live, owned = owners[path]
        rows.append({
            "root": ",".join(roots[entry["root"]]["keys"]),
            "path": path,
            "kind": kind,
            "withheld": entry["withheld"],
            "keep": _TOOLS_KEY in roots[entry["root"]]["keys"],
            "size_bytes": size,
            "size_partial": size_partial,
            "age_s": None if entry["mtime"] is None else max(0.0, time.time() - entry["mtime"]),
            "owner": mark,
            "owner_live": live,
            "owner_status": _status(in_use, live, owned),
            "in_use": in_use,
            "in_use_reason": _mark_reason(entry, mark_rel, words) if mark_rel is not None else None,
            "in_use_path": mark_path,
            "repo_name": _repo_named(entry["name"], repos),
            "cited": True,
            "cited_by": [{"repo": None, "record": mark_path}] if in_use and mark_path else [],
            "cited_count": None,
            "citations_partial": True,
            "citations_checked": False,
        })

    unfinished = any(e["kind"] == "dir" and not (r.get("d") and r.get("t")) for e, r in kept)
    next_cursor = _encode(fingerprint, kept) if unfinished else None
    no_owner = sorted(
        (r for r in rows if r["owner_status"] in ("unowned", "dead") and not r["keep"]),
        key=lambda r: (-r["size_bytes"], r["path"]),
    )
    outside = _outside_roots(roots, words, lists, registry)
    return {
        **outside,
        "rows": rows,
        "roots": roots,
        "owner_not_found": [{k: r[k] for k in _NO_OWNER_FIELDS} for r in no_owner],
        "size_unfinished": sum(1 for e, r in pairs if e["kind"] == "dir" and not r.get("d")),
        "in_use_unchecked": sum(1 for r in rows if r["in_use"] is None),
        "refusal_lists": lists,
        "note": NOTE if words is not None else f"{NAMES_ONLY_NOTE % lists} {NOTE}",
        "process_ms": round((time.thread_time() - started_cpu) * 1000, 1),
        "complete": next_cursor is None,
        "cursor": next_cursor,
    }


@register_op("box.root_inventory", params_schema=_SCHEMA)
def root_inventory(params: object, repo_root: Optional[Path] = None) -> dict:
    """Entries under the scratch, build, durable and tools roots with owner and in-use marks, and strays outside them.

    Each row carries size, age, owner, liveness and in-use marks. `keep` is true under `paths.tools_root`: installed
    tools and their weights, never in `owner_not_found`.
    `strays` lists, by name, age and probable maker, the unaccounted folders and files in the home folder, the
    roots' parents and their drive roots; nothing in them is opened. `off_root_settings` names machine-local
    scratch, staging, build and temp paths outside every documented root and registered repo, and
    `settings_unread` the settings files that could not be read.

    No argument is needed for a first page; pass the reply's `cursor` back until `complete`: the pass has
    ended. `size_unfinished` and `in_use_unchecked` count what it did not settle, such as entries that did
    not fit the cursor or appeared mid-pass. `refusal_lists` other than `ok` means names only: no entry was
    opened. `owner_not_found` is no verdict that an entry can go. Citations are not checked, so this is not a delete list.
    Optional `budget_ms` (default 150, max 400) bounds the work of one call. Reads only; deletes nothing.
    """
    p = params if isinstance(params, dict) else {}
    unknown = set(p) - set(_SCHEMA["properties"])
    if unknown:
        raise CallerFacingValidationError(f"box.root_inventory: unknown fields {sorted(unknown)}")
    cursor = p.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise CallerFacingValidationError("box.root_inventory: cursor must be a string")
    budget = p.get("budget_ms", DEFAULT_BUDGET_MS)
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= MAX_BUDGET_MS:
        raise CallerFacingValidationError(f"box.root_inventory: budget_ms must be an integer in 1..{MAX_BUDGET_MS}")
    return inventory(cursor, budget)
