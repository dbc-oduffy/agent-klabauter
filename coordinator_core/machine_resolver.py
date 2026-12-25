"""
machine_resolver.py — Python port of the machine/contributor resolver core
(cs_compute_machine, cs_compute_machine_live, cs_compute_contributor,
cs_compute_contributor_live).

Port of: coordinator-daily-branch.sh (DoE 2fbe0e77, 2026-07-19).
De-bash campaign: kill bash on the Windows critical path — this is the Zone-A
"machine_resolver" native op (import-only module, sibling shape to daily_branch.py).

Purpose: the external-primitive resolvers daily_branch.py's own docstring
explicitly carves OUT of that module's scope (registry / hostname / git-config
shell-outs, as opposed to pure branch-shape parsing). This module is that
carved-out half:
    cs_compute_machine        -> compute_machine
    cs_compute_machine_live   -> compute_machine_live
    cs_compute_contributor    -> compute_contributor
    cs_compute_contributor_live -> compute_contributor_live

Reuses existing agent-klabauter bindings rather than re-deriving them:
    coordinator_core._settings_home.machine_local_dir() — registry directory root
    socket.gethostname()                                — hostname primitive
    subprocess ['git', 'config', 'user.email']           — contributor-slug seed
    coordinator_core.daily_branch.sanitize_slug          — cs_sanitize_slug port
                                                             (raw-email -> slug)
    coordinator_core.ops.emit._slug.machine_slug         — final tail-sanitization
                                                             (lowercase + collapse
                                                             non-[a-z0-9] runs),
                                                             mirroring the bash
                                                             originals' trailing
                                                             `tr '[:upper:]' '[:lower:]'`
                                                             pipeline on every
                                                             resolved value.

Registry read is a DIRECT TOML read (no `machine-local` CLI subprocess) — this
port sits alongside coordinator_core.ops.check_machine_local_regeneratability,
which established the same in-process tomllib pattern for the identical
registry directory. `coordinator.machine_slug` / `coordinator.contributor_slug`
are flat quoted-dotted-key entries at the root of registry.local.toml /
registry.toml (not a promoted concern file) — confirmed against the tracked
templates/machine-local/registry.toml.example and a live registry.local.toml
instance. A `MACHINE_LOCAL_<KEY>` env escape hatch mirrors the real CLI's
env-var override rung (`_machine_local.py::_env_key`) so callers/tests can pin
a value without touching the on-disk registry.

`registry_get` (public since DR-071, 2026-07-22) is this same direct-tomllib
reader, promoted to a public name so the content-root anchor consumers listed on
its docstring can bind to `repos.content_root` reset-safely without duplicating
a second TOML parser. `_registry_get` is kept as an alias for this module's
own pre-existing internal callers.

`require_key` / `SettingsKeyMissing`: the refusing form of `registry_get`; an
unset or empty key raises the typed error naming the key, with no fallback.

Negative-spec (do NOT "fix" while porting):
  - Do NOT shell out to a `machine-local` CLI/binary or `_machine_local.py` —
    the whole point of this module is to be Windows-invocable without a shell
    trampoline; a direct tomllib read is the load-bearing choice.
  - Registry precedence here is registry.local.toml > registry.toml only (no
    concern-file layer) — `coordinator.*` keys are not a promoted concern
    namespace on any observed registry instance. If that ever changes, this
    module's `registry_get` needs its layer list extended, not silently
    reworked into the full `_machine_local.py::_build_resolution_layers` stack.
  - An empty-string registry value is treated as NOT FOUND (falls through to
    the next resolution rung) — mirrors the bash `[[ -n "$_slug" ]]` gate on
    the CLI's `get --default ""` result.

De-bash spawn-amplification hardening (2026-08-05, PM directive): the
`git config user.email` spawn on ``compute_contributor()``'s fallback rung
(registry key absent) is now process-lifetime-cached via
``_git_user_email_cached``/``reset_git_user_email_cache`` — same shape as
``subagent_sandbox.engine.resolve_git_root``'s cache (cache successes only,
never memoize a failure into a success, explicit reset seam). Do NOT let this
cache leak into ``compute_contributor_live()`` — that function calls
``_git_user_email_uncached`` directly and must keep spawning fresh every
call; see each function's own docstring.

Repo-root cache-key fix (2026-08-15, C7): ``_git_user_email_cached`` was
``lru_cache(maxsize=1)`` and ZERO-ARG, and ``_git_user_email_uncached`` ran
`git config --get user.email` with no ``cwd=``. Under a spawn-per-call
process this was inert (one process, one cwd), but under the warm resident
engine (DR-315) a single process resolves contributors for clients in
DIFFERENT repos — a missing-key COLLISION, not staleness: the first repo's
resolved email is silently served to every other repo's resolution for the
rest of the process. Fixed by keying the cache on the resolved repo root
(``_resolve_repo_root``) AND passing that same root as ``cwd=`` to the
underlying `git config` spawn, so the value cached under a given key is
actually resolved against that key's directory. ``_resolve_repo_root``
(``coordinator_core._repo_root_probe.resolve_repo_root``, shared with
``person_resolver``) is memoized per AMBIENT cwd (2026-08-16, review-
integrator P2 fix) rather than per call — see that module's own docstring
for why a spawn on every cache-hit-computing call was itself a regression
this fix closes, and why the memo is keyed on cwd (not a single slot) to
avoid recreating the exact missing-key collision this note describes.

Circular-import note (2026-07-22): ``coordinator_core.ops.emit._slug`` (the
tail-sanitizer, see ``_tail_slug`` below) is imported lazily, function-local,
rather than at module level. Importing ANY name under ``coordinator_core.ops``
forces Python to first fully execute ``coordinator_core/ops/__init__.py``,
which (default/eager mode) walks its full op-module list — including
``content_root``'s transitive chain back to THIS module's ``registry_get``.
A module-level import here raced that cascade: whichever of
{``machine_resolver``, ``coordinator_core.ops``} was imported first left the
other partially initialized, so the loser's needed name (``registry_get``,
not yet defined at that point in this file) failed to resolve. Deferring the
``ops.emit._slug`` import to call time — after this module has finished
executing top to bottom — sidesteps the race entirely; it doesn't matter
which side the eager-import cascade reaches first, because by the time
``_tail_slug`` is actually called, this module is always fully initialized.
"""

from __future__ import annotations

import contextvars
import datetime
import functools
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping, Optional

from coordinator_core import _settings_home
from coordinator_core._repo_root_probe import (
    reset_repo_root_memo as _reset_repo_root_memo,
    resolve_repo_root as _resolve_repo_root,
)
from coordinator_core.daily_branch import sanitize_slug
from coordinator_core.shared_read import read_bytes_shared
from coordinator_core.win_portability import same_path as _same_path


_GIT_TIMEOUT = 10


def atomic_write_bytes(path, data: bytes) -> None:
    """``atomic_replace.atomic_write_bytes``, imported at first write: its
    ``tempfile`` closure (~7ms) stays off every read-only cold hook process."""
    from coordinator_core.atomic_replace import atomic_write_bytes as _write

    _write(path, data)


def _tail_slug(value: str) -> str:
    """Final tail-sanitization rung (lowercase + collapse non-``[a-z0-9]``
    runs) — thin call-time-deferred wrapper around
    ``coordinator_core.ops.emit._slug.machine_slug``. See the module
    docstring's "Circular-import note" for why this import is function-local
    rather than hoisted to module level."""
    from coordinator_core.ops.emit._slug import machine_slug

    return machine_slug(value)


# ---------------------------------------------------------------------------
# Registry read (direct TOML, no CLI subprocess)
# ---------------------------------------------------------------------------


def registry_dir() -> Path:
    """Resolve the machine-local registry directory.

    ``MACHINE_LOCAL_REGISTRY_DIR`` env override (test isolation) takes
    precedence over the settings-home-derived default — mirrors the same
    override rung used by ``check_machine_local_regeneratability._resolve_registry_dir``.

    Public since the ``refresh-plugin-live-install.py`` split-brain fix
    (2026-07-28): this is now the SOLE registry-directory ladder — every
    caller that needs "where is the machine-local registry" (gate checks,
    field-value reads via ``registry_get`` below) MUST resolve through this
    one function, never re-derive `os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    or <settings-home fallback>` inline. A second hand-written copy of this
    ladder is exactly the split-brain this fix closed — see that CLI's
    ``main()`` and ``_read_registry`` docstring for the incident.
    """
    override = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    if override:
        return Path(override)
    return _settings_home.machine_local_dir()


# Legacy alias — retained for any pre-existing internal callers that predate
# the public promotion above. New callers should use ``registry_dir`` directly.
_registry_dir = registry_dir


#: path -> ((mtime_ns, size), parsed). A warm engine resolves ~8 keys per emit, each re-reading and
#: re-parsing the same registry files (~1ms apiece); the stat pair is the freshness check. Trap: callers
#: share the returned dict and must not mutate it.
_TOML_MEMO: dict = {}

_STAT_SCOPE: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("registry_stat_scope", default=None)


class registry_call_scope:
    """Within this block each registry file is stat'ed once; the next block stats it afresh.

    Outside a block every read stats the file, so an edit is seen by the next call."""

    __slots__ = ("_token",)

    def __enter__(self) -> None:
        self._token = _STAT_SCOPE.set({})

    def __exit__(self, *exc_info: object) -> None:
        _STAT_SCOPE.reset(self._token)


def _shared_stat(path) -> Optional[os.stat_result]:
    """``os.stat(path)``, or None when it fails; shared inside an open ``registry_call_scope``."""
    scope = _STAT_SCOPE.get()
    key = str(path)
    if scope is not None and key in scope:
        return scope[key]
    try:
        st: Optional[os.stat_result] = os.stat(path)
    except OSError:
        st = None
    if scope is not None:
        scope[key] = st
    return st


def _load_toml(path: Path) -> dict:
    st = _shared_stat(path)
    if st is None:
        return {}
    if not stat.S_ISREG(st.st_mode):
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    held = _TOML_MEMO.get(str(path))
    if held is not None and held[0] == stamp:
        return held[1]
    parsed = _parse_toml(path)
    _TOML_MEMO[str(path)] = (stamp, parsed)
    return parsed


def _parse_toml(path: Path) -> dict:
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        # Pre-3.11 interpreter without the tomllib stdlib module and without the
        # tomli backport installed: degrade to "registry not found" rather than
        # raising — same graceful-degradation contract as the malformed-file
        # case below. Not expected to fire under this repo's Python 3.11+ floor.
        try:
            import tomli as _tomllib  # type: ignore[no-redef]
        except ImportError:
            return {}
    try:
        return _tomllib.loads(read_bytes_shared(path).decode("utf-8"))
    except Exception:  # noqa: BLE001 — faithful catch-all; a malformed registry degrades to "not found"
        return {}


def _read_text_shared(path: Path) -> str:
    """``Path.read_text`` semantics (universal newlines) over a share-delete read."""
    return read_bytes_shared(path).decode("utf-8").replace("\r\n", "\n")


def _flatten(data: dict, prefix: str = "") -> dict:
    """Flatten nested TOML tables into dotted keys.

    Mirrors ``_machine_local.py::_flatten_nested`` so both natural table
    syntax (``[coordinator]\\nmachine_slug = "..."``) and the flat
    quoted-dotted-key form (``"coordinator.machine_slug" = "..."``) resolve
    to the same canonical key.
    """
    out: dict = {}
    for k, v in data.items():
        if k in ("schema", "concerns"):
            continue
        full = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, prefix=f"{full}."))
        else:
            out[full] = v
    return out


def load_flat_registry_file(path: Path) -> dict:
    """Public wrapper: load and flatten ONE registry TOML file — no
    multi-file resolution/precedence, that's ``registry_get``'s job. Exists
    for callers that need a specific file's raw declared keys (e.g. "is this
    key EXPLICITLY declared empty in the tracked ``registry.toml``, as
    opposed to absent" — a distinction ``registry_get``'s merged
    not-found-collapses-to-None contract can't express) without reaching
    into the ``_load_toml``/``_flatten`` privates directly."""
    return _flatten(_load_toml(path))


def _env_override_key(key: str) -> str:
    """Convert a dotted registry key to its env-var override name (mirrors ``_machine_local.py::_env_key``)."""
    return "MACHINE_LOCAL_" + key.upper().replace(".", "_")


def registry_get(key: str, *, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Resolve a dotted registry key, or None if unresolved.

    `environ` (default: process ``os.environ``) is the mapping the ``MACHINE_LOCAL_<KEY>`` override is read from.

    Resolution order: ``MACHINE_LOCAL_<KEY>`` env override -> ``<c>.local.toml``
    -> ``<c>.toml`` (``<c>`` a concern in registry.toml ``concerns``) ->
    registry.local.toml -> registry.toml. Empty-string values are treated as not-found (see module
    docstring negative-spec).

    Public promotion (DR-071, 2026-07-22): this is the direct-tomllib registry
    reader every content-root anchor consumer (``coordinator_core.content_root``,
    ``coordinator_core.trusted_root_guard``, ``coordinator_core.
    resolve_coordinator_clone``, ``coordinator_core.install._shared``) now binds
    ``repos.content_root`` reads to, in preference to the ``machine-local`` CLI —
    the CLI's reader/exec bits live under the resettable ``~/.claude/bin/``, so
    a Claude Code reset that wipes ``~/.claude`` breaks the CLI even though the
    registry TOML under settings-home survives untouched. "``machine-local get``
    works" is therefore not proof of reset-survival; a direct read of this
    function is.

    A stored value of the form ``${other.key}[/tail]`` is expanded here; a cycle, a depth over
    ``_KEYREF_MAX_DEPTH`` or an unset target yields None, never the raw reference.
    """
    return _registry_get_expanded(key, (), environ)


# Grammar: a value that is wholly ``${key}`` or ``${key}`` followed by a tail starting with a forward or back slash.
_KEYREF_RE = re.compile(r"^\$\{([A-Za-z0-9_][A-Za-z0-9_.\-]*)\}((?:[/\\].*)?)$", re.DOTALL)
_KEYREF_MAX_DEPTH = 8


def _registry_get_expanded(key: str, chain: tuple, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    val = _registry_get_exact(key, environ)
    if val is None:
        return None
    m = _KEYREF_RE.match(val)
    if m is None:
        return val
    ref, tail = m.group(1), m.group(2)
    chain = chain + (key,)
    if ref in chain or len(chain) >= _KEYREF_MAX_DEPTH:
        return None
    base = _registry_get_expanded(ref, chain, environ)
    if not base:
        return None
    if not tail:
        return base
    return base.rstrip("/\\") + "/" + tail.lstrip("/\\")


def expand_keyref(value: str, lookup: Callable[[str], Optional[object]]) -> str:
    """`value` with a leading ``${other.key}`` replaced by `lookup(other.key)`, for a reader that holds the registry
    file itself. "" when the reference is unset, a cycle or too deep; never the raw reference."""
    tail = ""
    for _ in range(_KEYREF_MAX_DEPTH):
        m = _KEYREF_RE.match(value)
        if m is None:
            return value.rstrip("/\\") + tail if tail else value
        if m.group(2):
            tail = "/" + m.group(2).lstrip("/\\") + tail
        value = str(lookup(m.group(1)) or "").strip()
        if not value:
            return ""
    return ""


class SettingsKeyMissing(LookupError):
    """A settings-home key is unset (or empty) on this machine; ``.key`` names it."""

    code = "settings-key-missing"

    def __init__(self, key: str):
        self.key = key
        super().__init__(
            f"settings-home key '{key}' is not set on this machine; "
            f"provision it with `machine-local set {key} <value>`"
        )


def require_key(key: str) -> str:
    """Return ``registry_get(key)``; raise ``SettingsKeyMissing`` when it is unset."""
    value = registry_get(key)
    if value is None:
        raise SettingsKeyMissing(key)
    return value


REGISTRY_LAYER_FILES = ("registry.toml", "registry.local.toml")


def _flatten_concern(concern: str, data: dict, prefix: Optional[str] = None) -> dict:
    """Flatten one concern file under ``<concern>.``; a top-level ``[<concern>]``
    table is not double-prefixed. Mirrors ``_machine_local.py::_flatten_concern``."""
    out: dict = {}
    base = prefix if prefix is not None else f"{concern}."
    for k, v in data.items():
        if k == "schema":
            continue
        if prefix is None and k == concern and isinstance(v, dict):
            out.update(_flatten_concern(concern, v, f"{concern}."))
            continue
        full = f"{base}{k}"
        if isinstance(v, dict):
            out.update(_flatten_concern(concern, v, f"{full}."))
        else:
            out[full] = v
    return out


def _non_empty(flat: dict, key: str) -> Optional[str]:
    if key not in flat:
        return None
    val = flat[key]
    if isinstance(val, list):
        val = "\n".join(str(i) for i in val)
    return str(val) or None


def registry_dirs_checked() -> list:
    """Ordered registry dirs a per-key read tries: canonical first, legacy as fallback.

    ``MACHINE_LOCAL_REGISTRY_DIR`` names exactly one dir. A ``registry_dir`` replaced
    away from the settings-home default (test seam) is likewise the only dir.
    """
    primary = registry_dir()
    dirs = _settings_home.read_registry_dirs()
    if not dirs or os.path.normcase(os.path.normpath(str(dirs[0]))) != os.path.normcase(
        os.path.normpath(str(primary))
    ):
        return [primary]
    if dirs[0].parent.name != _settings_home.LEGACY_SETTINGS_DIR_NAME:
        return list(dirs)
    canonical = [d for d in dirs if d.parent.name == _settings_home.SETTINGS_DIR_NAME]
    return canonical + [d for d in dirs if d not in canonical]


def _registry_get_exact(key: str, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """env -> per registry dir (canonical, then legacy): <c>.local.toml -> <c>.toml ->
    registry.local.toml -> registry.toml, where <c> is a concern listed in that dir's
    registry.toml `concerns` (the machine-local CLI's layer order,
    ``_build_resolution_layers``). The first non-empty hit wins, so a key set only in
    the legacy dir still resolves. Only the concern files named by the key's first
    segment are read."""
    env_override = (os.environ if environ is None else environ).get(_env_override_key(key))
    if env_override:
        return env_override
    for reg_dir in registry_dirs_checked():
        found = _registry_get_in_dir(key, reg_dir)
        if found is not None:
            return found
    return None


def _registry_get_in_dir(key: str, reg_dir: Path) -> Optional[str]:
    registry = _load_toml(reg_dir / "registry.toml")
    concerns = registry.get("concerns", [])
    concerns = [str(c) for c in concerns] if isinstance(concerns, list) else []

    first_seg = key.split(".")[0]
    if first_seg in concerns:
        for fname in (f"{first_seg}.local.toml", f"{first_seg}.toml"):
            found = _non_empty(_flatten_concern(first_seg, _load_toml(reg_dir / fname)), key)
            if found is not None:
                return found
    if first_seg.lower() in {c.lower() for c in concerns}:
        return None

    found = _non_empty(_flatten(_load_toml(reg_dir / "registry.local.toml")), key)
    if found is not None:
        return found
    return _non_empty(_flatten(registry), key)


class RegistryUnreadable(LookupError):
    """The registry cannot say whether ``.key`` is set, or to what."""

    code = "registry-unreadable"

    def __init__(self, key: str, detail: str) -> None:
        self.key = key
        super().__init__(f"registry key '{key}' cannot be read: {detail}")


#: path -> ((mtime_ns, size), parsed), good parses only. Separate from ``_TOML_MEMO``, which
#: holds a failed parse as ``{}``.
_STRICT_TOML_MEMO: dict = {}


def _load_toml_strict(key: str, path: Path) -> dict:
    """The parsed file, ``{}`` only when it is missing; RegistryUnreadable otherwise."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise RegistryUnreadable(key, f"{path} is not a regular file")
        stamp = (st.st_mtime_ns, st.st_size)
        held = _STRICT_TOML_MEMO.get(str(path))
        if held is not None and held[0] == stamp:
            return held[1]
        parsed = _parse_toml_text_strict(read_bytes_shared(path).decode("utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except RegistryUnreadable:
        raise
    except Exception as exc:  # noqa: BLE001 -- every other failure is "unreadable", never "unset"
        raise RegistryUnreadable(key, f"{path}: {type(exc).__name__}") from exc
    _STRICT_TOML_MEMO[str(path)] = (stamp, parsed)
    return parsed


def _strict_hit(key: str, flat: dict, path: Path) -> Optional[str]:
    found = _non_empty(flat, key)
    if found is None and any(k.startswith(f"{key}.") for k in flat):
        raise RegistryUnreadable(key, f"{path} writes it as a table")
    return found


def _registry_get_in_dir_strict(key: str, reg_dir: Path) -> Optional[str]:
    """``_registry_get_in_dir``'s layer order over strict reads."""
    registry_path = reg_dir / "registry.toml"
    registry = _load_toml_strict(key, registry_path)
    concerns = registry.get("concerns", [])
    concerns = [str(c) for c in concerns] if isinstance(concerns, list) else []

    first_seg = key.split(".")[0]
    if first_seg in concerns:
        for fname in (f"{first_seg}.local.toml", f"{first_seg}.toml"):
            path = reg_dir / fname
            found = _strict_hit(key, _flatten_concern(first_seg, _load_toml_strict(key, path)), path)
            if found is not None:
                return found
    if first_seg.lower() in {c.lower() for c in concerns}:
        return None

    local_path = reg_dir / "registry.local.toml"
    found = _strict_hit(key, _flatten(_load_toml_strict(key, local_path)), local_path)
    if found is not None:
        return found
    return _strict_hit(key, _flatten(registry), registry_path)


def registry_get_strict(key: str, *, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """``registry_get`` that separates unset from unreadable.

    Same precedence and result. None means unset (missing directory or file, absent key, empty
    string). Raises ``RegistryUnreadable`` when a consulted layer file exists but cannot be read
    or parsed, when the key is written as a table, or when a ``${ref}`` does not resolve.
    """

    def _resolve(name: str, chain: tuple) -> Optional[str]:
        val = (os.environ if environ is None else environ).get(_env_override_key(name)) or None
        if val is None:
            for reg_dir in registry_dirs_checked():
                val = _registry_get_in_dir_strict(name, reg_dir)
                if val is not None:
                    break
        m = _KEYREF_RE.match(val) if val is not None else None
        if m is None:
            return val
        ref, tail = m.group(1), m.group(2)
        chain = chain + (name,)
        base = None
        if ref not in chain and len(chain) < _KEYREF_MAX_DEPTH:
            base = _resolve(ref, chain)
        if not base:
            raise RegistryUnreadable(key, f"reference ${{{ref}}} does not resolve")
        if not tail:
            return base
        return base.rstrip("/\\") + "/" + tail.lstrip("/\\")

    return _resolve(key, ())


# Legacy alias — retained for the pre-existing internal callers in this module
# (``compute_machine``/``compute_contributor``) that predate the DR-071 public
# promotion. New external callers should import ``registry_get`` directly.
_registry_get = registry_get


_REGISTRY_TARGET_FILE = "registry.local.toml"

_REGISTRY_NEW_FILE_HEADER = (
    "# registry.local.toml  (created by `machine-local set`)\n"
    "#\n"
    "# WARNING: Use `machine-local set <key> <value>` to add or change values.\n"
    "# Direct hand-edits are fragile: they do not reproduce on reinstall and\n"
    "# will not transfer automatically to a new machine.\n"
    "schema = 1\n"
)


#: A TOML table or array-of-tables header line. Anchored to a whole line so a
#: nested array value's continuation line (`[1, 2],`) never reads as one.
_TOML_TABLE_HEADER_RE = re.compile(r"^[ \t]*\[\[?[^\]\n]+\]\]?[ \t]*(#.*)?$", re.MULTILINE)


def _parse_toml_text_strict(text: str) -> dict:
    """``tomllib.loads`` that RAISES on malformed content -- the post-write
    check in ``registry_set`` must never mistake a corrupt rewrite for an
    empty-but-valid one, which is exactly what ``_parse_toml_text``'s
    degrade-to-``{}`` contract would do."""
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        import tomli as _tomllib  # type: ignore[no-redef]
    return _tomllib.loads(text)


def _parse_toml_text(text: str) -> dict:
    """Best-effort ``tomllib.loads`` over in-memory text — malformed content
    degrades to ``{}`` (mirrors ``_load_toml``'s own graceful-degradation
    contract; this call site only ever consults the result for an
    idempotency comparison, never as the sole source of truth)."""
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            import tomli as _tomllib  # type: ignore[no-redef]
        except ImportError:
            return {}
    try:
        return _tomllib.loads(text)
    except Exception:  # noqa: BLE001 — faithful catch-all, see docstring
        return {}


def _same_path(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        return os.path.normcase(os.path.realpath(os.path.expanduser(p)))

    return norm(a) == norm(b)


def registry_set(key: str, value: str) -> None:
    """Write one flat, root-namespace registry key into
    ``registry.local.toml`` — in-process, no ``machine-local`` CLI
    subprocess.

    Restoration note (2026-08-19): ``coordinator_core.install.first_run.
    _seed_machine_local_registry`` used to shell out to the ``machine-local``
    CLI binary (``coordinator/bin/machine-local`` and its ``.cmd``/``.ps1``
    Windows twins) to perform this write. That binary was deleted in
    ``3bd2738f4`` (2026-08-14, "C5: delete the three dead bareword
    forwarders and their Windows twins") as unreachable dead code — correct
    on its own terms (nothing on PATH ever resolved those files), but it
    silently broke Step 3's registry seed, which guarded on the binary's
    existence and had nothing left to spawn from that date forward. This
    function restores the capability as a genuine in-process write rather
    than resurrecting a forwarder with nothing left to forward to — do NOT
    "fix" this by re-adding a `_run([machine_local_bin, "set", ...])` spawn.
    The real, full-featured ``machine-local`` CLI still lives at
    ``<settings-home>/bin/machine-local`` for interactive/operator use; this
    function is a narrower, purpose-built writer for this module's own
    single-writer ``repos.*`` namespace, not a reimplementation of it.

    Scope: ONLY the flat, root-namespace ``"<key>" = '<value>'`` shape — the
    same shape ``repos.*`` and ``publish.mirrors.*`` path keys always use
    (never promoted to a concern-file namespace — see
    ``merged_flat_registry``'s docstring). Does not handle table-form
    definitions, concern-namespaced keys, or array values; a caller needing
    those must go through the real ``machine-local`` CLI.

    Shape sanctioned for exactly this single-writer-namespaced-table case by
    coordinator-content-repo's ``coordinator-content-repo coordinator/docs/wiki/hook-best-practices/machine-local-registry.md``: "Append-only
    writers that structurally preserve sibling tables (read ->
    tomllib-parse-absent-check -> append -> atomic os.replace) satisfy the
    preserve-unrelated-tables property by construction and need no
    provenance."

    Idempotent: a key already present with the same value is a no-op (no
    file write at all — the journal contract this feeds needs to tell a
    genuinely-performed write from a no-op). A key present with a DIFFERENT
    value has its single line replaced in place — never a blind append,
    since TOML forbids redefining a top-level key and a naive append would
    corrupt the file on next read.

    Raises ``ValueError`` if ``value`` cannot be represented as a TOML
    literal string (contains ``'`` or a newline) — TOML literal strings have
    no escape mechanism, matching the real CLI's own refusal policy. Raises
    ``OSError`` on a genuine filesystem failure. Callers seeding multiple
    keys should catch both and warn-and-continue per key.
    """
    if "'" in value or "\n" in value:
        raise ValueError(
            f"registry_set({key!r}, ...): value cannot be written as a TOML "
            "literal string (contains a single quote or a newline)"
        )

    reg_dir = registry_dir()
    target_path = reg_dir / _REGISTRY_TARGET_FILE

    # Computed here once so a ValueError and the already-correct no-op surface before any spawn;
    # the replace verb re-derives the text from whatever it finds when a retry is needed.
    current = _read_text_shared(target_path) if target_path.is_file() else ""
    if _registry_set_text(current, key, value) is None:
        return  # already correct -- no-op, no write, no journal-worthy mutation

    def _text_fn(old_text: str) -> str:
        new_content = _registry_set_text(old_text.replace("\r\n", "\n"), key, value)
        return old_text if new_content is None else new_content

    _replace_registry_or_raise(
        reg_dir, _text_fn, lambda old_text: _trapped_key_copies(old_text, key), f"registry_set({key!r}, ...)",
    )


def _trapped_key_copies(old_text: str, key: str) -> list:
    """Dotted leaf keys of mis-scoped copies of root ``key`` (the same flat line under a table header).

    These are the only keys a rewrite of ``key`` may drop on purpose; the replace verb refuses any other loss."""
    try:
        held = _flatten(_parse_toml_text(old_text))
    except Exception:  # noqa: BLE001 -- unparseable: the verb has nothing structured to protect
        return []
    return [k for k in held if k != key and k.endswith("." + key)]


def _registry_set_text(content: str, key: str, value: str) -> "str | None":
    """``content`` with ``key`` set at registry root, or None when it already holds ``value`` there.

    Raises ``ValueError`` when the rewrite does not read back with the key at root."""
    if not content:
        content = _REGISTRY_NEW_FILE_HEADER

    date_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_line = f"\"{key}\" = '{value}'  # set {date_tag}"

    # A root key must be written ABOVE the first `[table]` header. TOML scopes
    # every key after a header into that table, so a key appended to the end
    # of a file that ends in a table silently becomes `<table>.<key>` and
    # never resolves at root (2026-09-12: six `p4.*` workspace keys landed
    # under `[plugin.mirrors.project-rag]` and every p4 edit was denied).
    header = _TOML_TABLE_HEADER_RE.search(content)
    root_end = header.start() if header else len(content)
    root, tables = content[:root_end], content[root_end:]

    pattern = re.compile(r'^"' + re.escape(key) + r'"\s*=.*$', re.MULTILINE)
    match = pattern.search(root)
    # Lines for this exact key found BELOW a header are earlier mis-scoped
    # writes by this function: a root-namespace dotted key has no meaning
    # inside a table. They are migrated out, not left trapped.
    trapped = list(pattern.finditer(tables))
    if match and not trapped:
        existing_value = _flatten(_parse_toml_text(content)).get(key)
        if existing_value == value:
            return None
    for m in reversed(trapped):
        end = m.end() + 1 if tables[m.end():m.end() + 1] == "\n" else m.end()
        tables = tables[: m.start()] + tables[end:]
    if match:
        root = root[: match.start()] + new_line + root[match.end() :]
    elif header:
        stripped = root.rstrip("\n")
        root = (stripped + "\n" if stripped else "") + new_line + "\n\n"
    else:
        if root and not root.endswith("\n"):
            root += "\n"
        root = root + new_line + "\n"
    new_content = root + tables

    # Fail loud rather than silently re-scope: the rewrite must read back with
    # this key at ROOT carrying the value just written, or nothing is replaced.
    if _flatten(_parse_toml_text_strict(new_content)).get(key) != value:
        raise ValueError(
            f"registry_set({key!r}, ...): the rewritten {_REGISTRY_TARGET_FILE} does not "
            "resolve this key at root; refusing to write it"
        )
    return new_content


def _replace_registry_or_raise(reg_dir: Path, text_fn, removes_fn, what: str) -> None:
    """Rewrite ``registry.local.toml`` through ``ml_replace_registry`` (the one durable, locked,
    key-loss-refusing writer); ``OSError`` when it refuses or cannot run. Imported lazily: this
    module is imported by low-level code, and ``coordinator_core.install`` must not load with it."""
    from coordinator_core.coordinator_root import _resolve_plugin_root_for_machine_local
    from coordinator_core.install._shared import ml_replace_registry

    plugin_root = _resolve_plugin_root_for_machine_local(Path(__file__).resolve().parent.parent)
    ok, reason = ml_replace_registry(
        text_fn,
        removes_fn=removes_fn,
        registry_dir=str(reg_dir),
        plugin_root=str(plugin_root) if plugin_root else None,
    )
    if not ok:
        raise OSError(f"{what}: {_REGISTRY_TARGET_FILE} not written: {reason}")


def registry_unset(key: str) -> bool:
    """Remove one flat root-namespace key line from ``registry.local.toml``
    in-process. Returns True when a line was removed, False when the key was
    absent there (a key held only in ``registry.toml`` is left alone).
    Raises ``OSError`` on a genuine filesystem failure.
    """
    target_path = registry_dir() / _REGISTRY_TARGET_FILE
    try:
        content = _read_text_shared(target_path)
    except FileNotFoundError:
        return False
    pattern = re.compile(r'^"' + re.escape(key) + r'"\s*=.*\n?', re.MULTILINE)
    if not pattern.search(content):
        return False

    def _text_fn(old_text: str) -> str:
        return pattern.sub("", old_text.replace("\r\n", "\n"))

    _replace_registry_or_raise(target_path.parent, _text_fn, lambda old_text: [key, *_trapped_key_copies(old_text, key)], f"registry_unset({key!r})")
    return True


def merged_flat_registry() -> dict:
    """Merge `registry.local.toml` over `registry.toml` (local wins), flattened
    to dotted keys, via a direct `tomllib` read — no `machine-local` CLI
    subprocess.

    Promoted from `coordinator_core.ops.discover_working_repos._merged_flat_registry`
    (2026-08-16) — the same helper, given a shared home so a MULTI-KEY caller
    (one that needs to enumerate a whole `repos.*`/`prefix.*` namespace rather
    than resolve a single dotted key, for which `registry_get` above is
    already the whole answer) does not reinvent this merge per call site.
    `repos.*` and `publish.mirrors.*` path keys are confirmed root-namespace-only
    keys (never a promoted concern-file namespace — see
    `_machine_local.py::_flatten_nested`'s docstring and its
    concern-namespace-exclusivity check), so the same two-file precedence
    chain `registry_get` uses is sufficient here; no concern-file layer is
    consulted.

    Best-effort, matching every caller's never-block contract: a missing or
    unreadable registry file degrades to `{}` for that file (see
    `load_flat_registry_file`/`_load_toml`), never raises.
    """
    reg_dir = registry_dir()
    merged: dict = {}
    merged.update(load_flat_registry_file(reg_dir / "registry.toml"))
    merged.update(load_flat_registry_file(reg_dir / "registry.local.toml"))
    return merged


# ---------------------------------------------------------------------------
# External workspaces: registered checkouts of other people's code
# (``external_workspaces.<key>.{path,kind,vcs,p4_client}``), kept apart from repos.*
# ---------------------------------------------------------------------------

_EXTERNAL_WS_PREFIX = "external_workspaces."
_EXTERNAL_WS_DEFAULT_KIND = "external-readonly"
_external_ws_cache: dict = {}


def _canon_path(p: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def _read_registry_file_strict(path: Path) -> Optional[dict]:
    """Flat keys of one registry file; ``{}`` when absent; ``None`` when present but unreadable."""
    if not path.is_file():
        return {}
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            import tomli as _tomllib  # type: ignore[no-redef]
        except ImportError:
            return None
    try:
        return _flatten(_tomllib.loads(read_bytes_shared(path).decode("utf-8")))
    except Exception:  # noqa: BLE001 — any read failure is "unreadable", never raised
        return None


def _mtime_ns(path: Path) -> int:
    st = _shared_stat(path)
    return -1 if st is None else st.st_mtime_ns


def _external_ws_fields(flat: dict) -> dict:
    """``{workspace name: {field: value}}`` from the flattened registry's ``external_workspaces.*`` keys."""
    fields: dict = {}
    for k, v in flat.items():
        if not k.startswith(_EXTERNAL_WS_PREFIX):
            continue
        name, _, field = k[len(_EXTERNAL_WS_PREFIX):].rpartition(".")
        if name:
            fields.setdefault(name, {})[field] = v
    return fields


def _external_workspace_state() -> tuple:
    """``(roots, readable, posix_paths)``, cached per process on registry_dir and both files' mtimes.

    ``posix_paths`` maps key to the case-preserved posix realpath, kept apart from the
    normcased ``roots[key]["path"]``.
    """
    try:
        reg_dir = registry_dir()
        key = (
            str(reg_dir),
            _mtime_ns(reg_dir / "registry.toml"),
            _mtime_ns(reg_dir / "registry.local.toml"),
        )
    except Exception:  # noqa: BLE001 — an unresolvable settings home must not raise out of a guard
        return {}, False, {}
    hit = _external_ws_cache.get(key)
    if hit is not None and hit[2] == _external_ws_dir_signature(hit[0]):
        return hit[0], hit[1], hit[3]
    roots: dict = {}
    posix_paths: dict = {}
    readable = True
    flat: dict = {}
    for name in ("registry.toml", "registry.local.toml"):
        part = _read_registry_file_strict(reg_dir / name)
        if part is None:
            readable = False
            continue
        flat.update(part)
    if readable:
        for name, f in _external_ws_fields(flat).items():
            raw = f.get("path")
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                if not os.path.isdir(raw):
                    continue
                canon = _canon_path(raw)
                posix = Path(os.path.realpath(raw)).as_posix()
            except Exception:  # noqa: BLE001
                continue
            vcs = f.get("vcs")
            p4c = f.get("p4_client")
            purpose = f.get("purpose")
            topic = f.get("topic")
            roots[name] = {
                "path": canon,
                "kind": _EXTERNAL_WS_DEFAULT_KIND,
                "vcs": vcs.strip() if isinstance(vcs, str) else "",
                "p4_client": p4c.strip() if isinstance(p4c, str) else "",
                "purpose": purpose.strip() if isinstance(purpose, str) else "",
                "topic": topic.strip() if isinstance(topic, str) else "",
            }
            posix_paths[name] = posix
    _external_ws_cache.clear()
    _external_ws_cache[key] = (roots, readable, _external_ws_dir_signature(roots), posix_paths)
    return roots, readable, posix_paths


def _external_ws_dir_signature(roots: dict) -> tuple:
    """Existence of each cached root, so a workspace dir created or removed after the
    registry was cached is not served stale."""
    return tuple(sorted((k, os.path.isdir(v["path"])) for k, v in roots.items()))


def external_workspace_roots() -> dict:
    """``{key: {"path": canon_path, "kind", "vcs", "p4_client", "purpose", "topic"}}`` over the merged registry.

    An entry counts only when ``path`` is a non-empty existing directory; an absent or
    unknown ``kind`` reads as ``external-readonly`` (fail closed); ``vcs``/``p4_client``/
    ``purpose``/``topic`` are the registered strings, stripped, ``""`` when absent.
    Zero spawns; never raises; ``{}`` on any read failure.
    """
    return dict(_external_workspace_state()[0])


def external_workspace_registered_paths() -> dict:
    """``{key: {"path", "url", "ref", "vcs"}}`` over the merged registry, missing directories kept.

    ``path`` is the registered string, stripped; ``url``/``ref``/``vcs`` are the registered
    strings, ``""`` when absent. An entry without a non-empty ``path`` is dropped. Unlike
    ``external_workspace_roots`` no existence check applies, so a workspace to rehydrate is
    listed. Zero spawns; never raises; ``{}`` on any read failure (see
    ``external_workspace_registry_readable``).
    """
    try:
        reg_dir = registry_dir()
        flat: dict = {}
        for name in ("registry.toml", "registry.local.toml"):
            part = _read_registry_file_strict(reg_dir / name)
            if part is None:
                return {}
            flat.update(part)
        out: dict = {}
        for name, f in _external_ws_fields(flat).items():
            raw = f.get("path")
            if not isinstance(raw, str) or not raw.strip():
                continue
            out[name] = {
                "path": raw.strip(),
                **{
                    k: (f[k].strip() if isinstance(f.get(k), str) else "")
                    for k in ("url", "ref", "vcs")
                },
            }
        return out
    except Exception:  # noqa: BLE001 — a view must not raise
        return {}


def research_targets() -> list:
    """Rows ``{key, path, purpose, topic, topic_source}`` for research clones, sorted by key.

    An entry is a research target when ``purpose == "research"`` or its key starts with
    ``research_``. ``path`` is the case-preserved posix realpath (what a sizing ref carries).
    ``purpose`` is the registered value, else ``"research"``; ``topic`` is the registered
    value (``topic_source`` ``"registered"``), else the entry path's parent directory name
    (``"path"``). Reads only ``external_workspaces.*``; zero spawns; never raises.
    """
    try:
        roots, _readable, posix_paths = _external_workspace_state()
        rows = []
        for key in sorted(roots):
            entry = roots[key]
            if entry["purpose"] != "research" and not key.startswith("research_"):
                continue
            path = posix_paths[key]
            if entry["topic"]:
                topic, source = entry["topic"], "registered"
            else:
                topic, source = Path(path).parent.name, "path"
            rows.append(
                {
                    "key": key,
                    "path": path,
                    "purpose": entry["purpose"] or "research",
                    "topic": topic,
                    "topic_source": source,
                }
            )
        return rows
    except Exception:  # noqa: BLE001 — a view must not raise
        return []


def resolve_research_target(name: str) -> Optional[str]:
    """The ``path`` of the research target keyed ``name``, else keyed ``"research_" + name``,
    else the path of the ``repos.<name>`` registry entry, else ``None``. Zero spawns."""
    try:
        by_key = {row["key"]: row["path"] for row in research_targets()}
        if name in by_key:
            return by_key[name]
        if "research_" + name in by_key:
            return by_key["research_" + name]
        return registered_repo_path(name)
    except Exception:  # noqa: BLE001
        return None


def registered_repo_path(name: str) -> Optional[str]:
    """The non-empty ``repos.<name>`` path in the merged machine-local registry, else ``None``."""
    try:
        if not name or "." in name:
            return None
        value = registry_value("repos." + name, merged_flat_registry())
        return value.strip() if value and value.strip() else None
    except Exception:  # noqa: BLE001
        return None


def external_workspace_registry_readable() -> bool:
    """False when a registry file exists but cannot be read; lets a guard tell
    "none registered" from "could not read"."""
    return _external_workspace_state()[1]


def external_workspace_containing(path: str) -> Optional[str]:
    """The registered key whose root equals or contains ``path``, else ``None``.

    Compares ``normcase(realpath(abspath(p)))`` on both sides, by equality or
    root + ``os.sep`` prefix.
    """
    if not path:
        return None
    try:
        target = _canon_path(path)
        for key, entry in _external_workspace_state()[0].items():
            root = entry["path"]
            if target == root or target.startswith(root.rstrip(os.sep) + os.sep):
                return key
    except Exception:  # noqa: BLE001
        return None
    return None


_DECLARED_ROSTER_FILENAME = "registry.toml"
"""The seeded, roster-declaring half of the two-file registry. `registry.toml`
is created once from the shipped `registry.toml.example` and carries the
`repos.*` keys the fleet declares; `registry.local.toml` carries whatever this
machine has since pointed at a path, including receive-only aliases nothing
declares. That asymmetry is the only on-disk signal separating a repo's
canonical registry key from an alias for the same path — see
`canonical_repo_key_for_root`."""


def declared_repo_keys() -> frozenset:
    """The `repos.*` keys declared in the seeded `registry.toml` roster.

    Membership, not value: a key declared with an empty string is still
    declared, which is exactly the distinction `load_flat_registry_file`
    exists to preserve and `registry_get`'s merged view collapses away.

    Best-effort like every other reader here — an absent or unreadable
    `registry.toml` yields an empty set, which degrades
    `canonical_repo_key_for_root` to its deterministic tie-break rather than
    raising into an identity path that must never raise.
    """
    return frozenset(
        key
        for key in load_flat_registry_file(registry_dir() / _DECLARED_ROSTER_FILENAME)
        if key.startswith("repos.")
    )


def canonical_repo_key_for_root(root, repo_key_paths: dict) -> Optional[str]:
    """The ONE `repos.*` key that owns `root`, or None when none matches.

    Several registry keys legitimately point at one repo: a repo carries its
    canonical key plus any receive-only alias under which siblings may address
    it (`repos.agent_klabauter` alongside `repos.example_orchestration_hub_repo`,
    `repos.dronesim` alongside `repos.dronesim_md`). Every caller that turns a
    path back into an identity — a memo's `from:` line above all — must pick the
    same key for the same repo, on every machine, whatever order the registry
    happens to enumerate.

    Ranking: a key declared in the seeded roster (`declared_repo_keys`) beats
    one that exists only in `registry.local.toml`, because the roster is what
    the fleet declares and the local file is where an alias gets pointed at a
    path afterwards. Remaining ties resolve lexicographically and log, so the
    answer is stable rather than merely arbitrary.

    Negative-spec: this does NOT dedupe the registry and does not make an alias
    unresolvable. An alias stays a valid address a sibling may send TO; it just
    never wins the reverse mapping, where exactly one answer is correct.
    """
    from coordinator_core.win_portability import same_path

    matches = sorted(
        key
        for key, path in repo_key_paths.items()
        if path and same_path(str(path), str(root))
    )
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]

    preferred = [key for key in matches if key in declared_repo_keys()]
    if len(preferred) == 1:
        return preferred[0]

    chosen = (preferred or matches)[0]
    import logging  # lazy: a cold hook process never reaches this warning

    logging.getLogger(__name__).warning(
        "canonical_repo_key_for_root: %s is registered under %d keys (%s) and "
        "the seeded roster does not single one out; taking %r by lexicographic "
        "tie-break. Declare the canonical key in registry.toml to fix the "
        "identity this repo sends under.",
        root,
        len(matches),
        ", ".join(matches),
        chosen,
    )
    return chosen


def _identity_repo_aliases() -> dict[str, str]:
    # Sibling reader:
    # coordinator/bin/lib/coordinator_registry.py's REPO_ALIASES (eager,
    # import-time). Keep both in sync by hand on any manifest-shape change.
    """`{registryKey: shortname}` from the DoE manifest's `identity.repoAliases` —
    the same projection `coordinator_registry.REPO_ALIASES` computes eagerly at
    import time in `coordinator/bin/lib/`, recomputed here lazily (function-local
    import — see module docstring's "Circular-import note") from the engine's own
    manifest reader (`coordinator_core.ops.fleet._memo_resolver.read_doe_identity`,
    the DR-071-laddered, graceful-degradation-to-`{}` reader every other
    identity/receiver surface in this repo already shares) rather than a second
    top-level manifest load on this hot-path module."""
    from coordinator_core.ops.fleet._memo_resolver import read_doe_identity

    return {
        entry["registryKey"]: entry["shortname"]
        for entry in read_doe_identity().get("repoAliases", [])
        if isinstance(entry, dict) and entry.get("registryKey") and entry.get("shortname")
    }


def _identity_central_canonical_id() -> str:
    # Sibling reader:
    # coordinator/bin/lib/coordinator_registry.py's _central_canonical_id().
    # Keep both in sync by hand on any manifest-shape change.
    """The single canonical central-EM identity string — `identity.
    centralReceiverIds[0]` in the DoE manifest, mirroring `coordinator_registry.
    _central_canonical_id()`'s own index-0-is-canonical convention (itself
    mirroring DoE's frontmatter validator). Degrades to the well-known default
    `"coordinator-content-repo-em"` when the manifest does not resolve — the same graceful-
    degradation floor every reader in `_memo_resolver` already uses; never
    raises."""
    from coordinator_core.ops.fleet._memo_resolver import read_doe_identity

    central_ids = read_doe_identity().get("centralReceiverIds") or []
    return central_ids[0] if central_ids else "coordinator-content-repo-em"


def repo_key_to_em_id(key: str) -> str:
    """Reverse a repos.<name> registry key to its EM identity string.

    Special-case: repos.content_root → the manifest-derived canonical central
    identity (see `_identity_central_canonical_id()` — identity.centralReceiverIds[0],
    currently "coordinator-content-repo-em"). "claude-central-em", "central-em" and "central"
    were RETIRED OUTRIGHT from identity.centralReceiverIds by DoE at their
    b787bf0f0 (2026-08-26): they are not aliases, not members of
    CENTRAL_RECEIVER_IDS, and do not resolve — their absence is the operative
    rule and a send to one is meant to fail loudly. Sequenced with this repo's
    own test_central_receiver_ids narrowing at 4164ae195.

    Otherwise applies the manifest's repoAliases for doctrine-shortname
    divergence (e.g. Example_game_workbench_repo → example-game-repo → example-game-repo-em), then
    converts remaining underscores to dashes.

    Callers are expected to pass fully-qualified `repos.<name>` keys; bare keys
    are handled defensively but unsupported.

    Negative-spec: the ~/.claude/home path is NOT special-cased here — central
    identity is anchored on repos.content_root, not the home directory.

    Moved 2026-09-12 (DoE e267d18336) from `coordinator/bin/lib/
    coordinator_registry.py` — that module is NOT on `coordinator_core`'s
    import path (DR-047), so the engine could not call it where it used to
    live. `coordinator_registry.repo_key_to_em_id` now delegates here.
    """
    if key == "repos.content_root":
        return _identity_central_canonical_id()
    shortname = key[len("repos."):] if key.startswith("repos.") else key
    canonical = _identity_repo_aliases().get(shortname)
    if canonical is not None:
        return canonical + "-em"
    return shortname.replace("_", "-") + "-em"


def em_id_for_root(root: Optional[str], repo_key_paths: dict[str, str]) -> str:
    """Resolve a repo root path to its EM identity string.

    Resolution order:
      1. root is None  → 'unknown-sender-em'
      2. root path-matches repo_key_paths['repos.content_root']  → the manifest-derived
         canonical central identity (see `_identity_central_canonical_id()`)
      3. root path-matches any other registered repos.* path   → repo_key_to_em_id(key),
         the key chosen by `canonical_repo_key_for_root` when
         several keys point at one repo (a canonical key plus its receive-only
         aliases) — never by whatever order the caller enumerated the registry in
      4. the group-em home (`group_em.gem_home.is_home`)  → 'group-em-em'
         (`gem_home.SENDER_ID`), never registered under repos.*
      5. unregistered git repo  → basename(root) + '-em'

    Negative-spec: the old ~/.claude/home special-case is REMOVED — ~/.claude is no
    longer a memo-identity anchor. Central identity flows through repos.content_root only.

    Moved 2026-09-12 (DoE e267d18336) from `coordinator/bin/lib/
    coordinator_registry.py` alongside `repo_key_to_em_id` — see that
    function's docstring for the DR-047 rationale. `coordinator_registry.
    em_id_for_root` now delegates here.
    """
    if root is None:
        return "unknown-sender-em"
    content_root_path = repo_key_paths.get("repos.content_root")
    if content_root_path and _same_path(str(root), str(content_root_path)):
        return _identity_central_canonical_id()
    key = canonical_repo_key_for_root(root, repo_key_paths)
    if key is not None:
        return repo_key_to_em_id(key)
    from coordinator_core.group_em import gem_home  # lazy: gem_home imports this module

    if gem_home.is_home(root):
        return gem_home.SENDER_ID
    return os.path.basename(str(root).rstrip("/\\")) + "-em"


def registry_value(key: str, flat: dict) -> Optional[str]:
    """Resolve one dotted key against `flat` (a `merged_flat_registry()`
    result), honoring the per-key `MACHINE_LOCAL_<KEY>` env override rung
    first — mirrors `registry_get`'s precedence (env override ->
    registry.local.toml -> registry.toml) exactly, since `merged_flat_registry`
    itself only merges the two TOML files and never consults the environment.

    Promoted alongside `merged_flat_registry` (2026-08-16) — see that
    function's docstring. A multi-key caller iterates every matched key, so
    the override is applied per-key here rather than inside
    `merged_flat_registry`, which has no per-key concept.
    """
    env_override = os.environ.get(_env_override_key(key))
    if env_override:
        return env_override
    val = flat.get(key)
    return None if val is None else str(val)


# ---------------------------------------------------------------------------
# Machine resolution
# ---------------------------------------------------------------------------


def _hostname_short() -> Optional[str]:
    """Return the short (domain-stripped) local hostname, or None on failure.

    `socket` is imported HERE, not at module scope. It costs ~4.3ms to import
    (it pulls `selectors` and `select` with it), this module is on the commit
    hot path via `content_root`, and `compute_machine` resolves
    `$COORDINATOR_MACHINE` and the settings file BEFORE it ever asks for a
    hostname -- so the eager import was paid by every op and consumed by
    almost none.
    """
    import socket

    try:
        h = socket.gethostname()
    except OSError:
        # One rung of the documented multi-tier fallback chain (see
        # compute_machine/compute_machine_live docstrings) — falls through to
        # $HOSTNAME or "unknown"; not logged since this runs on every op
        # invocation and a healthy environment never hits it.
        return None
    if not h:
        return None
    return h.split(".", 1)[0]


def compute_machine() -> str:
    """Port of cs_compute_machine — the coordinator machine name, always lowercase.

    Resolution order, first hit wins: the COORDINATOR_MACHINE env var, then the
    machine-local registry key coordinator.machine_slug, then the COMPUTERNAME
    env var, then the short hostname, then the HOSTNAME env var, then the
    literal "unknown". Pure-read: never writes to the registry.
    """
    m: Optional[str]
    override = os.environ.get("COORDINATOR_MACHINE", "")
    if override:
        m = override
    else:
        m = _registry_get("coordinator.machine_slug")
        if not m:
            computername = os.environ.get("COMPUTERNAME", "")
            if computername:
                m = computername
            else:
                m = _hostname_short()
                if not m:
                    m = os.environ.get("HOSTNAME", "") or None

    return _tail_slug(m or "unknown")


def compute_machine_live() -> str:
    """Port of cs_compute_machine_live — machine name without a registry read.

    Resolution order, first hit wins: the COORDINATOR_MACHINE env var, then the
    COMPUTERNAME env var, then the short hostname, then the HOSTNAME env var,
    then the literal "unknown". Seed source for the registry key and drift-detection
    comparator; avoids circularity with compute_machine's registry-preferring
    resolution.
    """
    m: Optional[str]
    override = os.environ.get("COORDINATOR_MACHINE", "")
    if override:
        m = override
    else:
        computername = os.environ.get("COMPUTERNAME", "")
        if computername:
            m = computername
        else:
            m = _hostname_short()
            if not m:
                m = os.environ.get("HOSTNAME", "") or None

    return _tail_slug(m or "unknown")


_UNOWNABLE_OWNERS = frozenset({"", "origin", "main"})


def compute_owner() -> str:
    """The branch-owner segment of `<owner>/<machine>/<date>` — whose branch this is.

    Resolution order, first usable hit wins: the COORDINATOR_BRANCH_OWNER env var,
    then the machine-local registry key coordinator.branch_owner, then the OS
    login (`getpass.getuser()`), then the literal "unknown". Each candidate is
    passed through `sanitize_slug`; one that sanitizes to empty, `origin` or
    `main` is skipped, since the engine never mints those owners.

    Negative spec: zero spawns (no `git config user.name`), pure-read (never
    writes the registry), never raises.
    """
    for source in (_owner_from_env, _owner_from_registry, _owner_from_login):
        slug = sanitize_slug(source() or "")
        if slug not in _UNOWNABLE_OWNERS:
            return slug
    return "unknown"


def _owner_from_env() -> Optional[str]:
    return os.environ.get("COORDINATOR_BRANCH_OWNER")


def _owner_from_registry() -> Optional[str]:
    return _registry_get("coordinator.branch_owner")


def _owner_from_login() -> Optional[str]:
    import getpass

    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry / no login env: fall to "unknown"
        return None


# ---------------------------------------------------------------------------
# Contributor resolution
# ---------------------------------------------------------------------------


# `_resolve_repo_root` is `coordinator_core._repo_root_probe.resolve_repo_root`
# (imported above) — a per-cwd-memoized shared probe. Review:
# review-integrator (P2, 2026-08-16) — this used to be a module-local,
# deliberately UNcached `git rev-parse --show-toplevel` spawn: correct in
# intent (the cwd is what varies call-to-call under the warm engine) but it
# meant a cache HIT on `_git_user_email_cached` still paid a fresh subprocess
# spawn just to compute the key, inverting this module's own
# spawn-elimination thesis. The shared probe also de-duplicates the
# near-identical copy that used to live in `person_resolver.py` (P3 nit).


def _git_user_email_uncached(cwd: Optional[str] = None) -> str:
    """Return `git config user.email`, or "" on any failure (missing git, no config, timeout).

    Uncached — spawns `git config` every call. This is the sole spawn site;
    ``compute_contributor_live()`` calls this directly with ``cwd=None``
    (never the cached wrapper below) so the `_live` contract — "bypass
    cached/registry state, observe current reality" — holds even after the
    caching added below for ``compute_contributor()``'s own fallback rung.
    ``cwd`` lets ``_git_user_email_cached`` pin the spawn to the same
    resolved repo root its cache is keyed on (see module docstring's
    "Repo-root cache-key fix" note) — ``cwd=None`` inherits the process's
    ambient directory, the original (defective) behaviour. Review:
    review-integrator (P3 nit, 2026-08-16) — this docstring previously named
    ``_git_user_email_for_non_live`` as the pinning call site; that function
    never calls this one directly, it goes through ``_git_user_email_cached``
    (which is what actually calls this with ``cwd=repo_root``).

    By design, this collapses several
    operationally-distinct failure modes ("git not installed" vs. "git
    present but repo/config corrupt") to the same "" signal; not a bug.
    """
    try:
        result = subprocess.run(
            ["git", "config", "--get", "user.email"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            cwd=cwd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


class _GitUserEmailResolutionFailed(Exception):
    """Internal-only signal so ``functools.lru_cache`` does NOT memoize a
    failed (empty) `git config user.email` resolution — mirrors
    ``subagent_sandbox.engine._GitRootResolutionFailed``: a transient
    failure (no git, no config, timeout) must not poison the cache for the
    rest of the process the way a successful resolution legitimately can."""


@functools.lru_cache(maxsize=None)
def _git_user_email_cached(repo_root: Optional[str]) -> str:
    """Process-lifetime cache of a resolved `git config user.email`, keyed on
    ``repo_root`` (failure is not memoized — see
    ``_GitUserEmailResolutionFailed``).

    Keyed on the resolved repo root (2026-08-15, C7) rather than
    ``maxsize=1``/zero-arg: under the warm resident engine (DR-315) one
    process resolves contributors for clients in different repos, so a
    single unkeyed slot is a missing-key COLLISION — the first repo's
    resolved email would otherwise be served to every other repo's
    resolution for the rest of the process. ``repo_root`` is also passed
    through as ``cwd=`` to the underlying spawn, so the cached value is
    actually resolved against the directory it is keyed on.

    Original ``maxsize=1`` was named per
    the reviewer's recommendation on the (since superseded) assumption that
    no caller changes cwd mid-process; the warm engine removed that
    assumption.
    """
    result = _git_user_email_uncached(cwd=repo_root)
    if not result:
        raise _GitUserEmailResolutionFailed()
    return result


def reset_git_user_email_cache() -> None:
    """Test/diagnostic escape hatch — clears the process-local
    ``_git_user_email_cached()`` cache, and the shared per-cwd repo-root memo
    (``coordinator_core._repo_root_probe``) alongside it. Call this in test
    teardown/setup for any test that stubs/varies the `git config user.email`
    spawn, since the cache is process-global and otherwise leaks a prior
    test's resolved value into a later one. The repo-root memo is included
    so a test that stubs `subprocess.run` (and therefore also answers the
    `git rev-parse` repo-root probe) does not leak a prior test's fake
    "resolved root" into a later one either."""
    _git_user_email_cached.cache_clear()
    _reset_repo_root_memo()


def _git_user_email_for_non_live() -> str:
    """Cached read used ONLY by ``compute_contributor()``'s own fallback rung
    (registry absent) — never by ``compute_contributor_live()``, which must
    always observe current reality. Resolves the current repo root (see
    ``_resolve_repo_root``, per-cwd-memoized) and uses it as the cache key, so
    a warm process serving different repos never cross-serves one repo's
    cached email to another. See ``reset_git_user_email_cache()``."""
    repo_root = _resolve_repo_root()
    try:
        return _git_user_email_cached(repo_root)
    except _GitUserEmailResolutionFailed:
        return ""


def _resolve_contributor_from_email(get_raw_email) -> str:
    """Shared sanitization pipeline for both the live and cached raw-email
    sources: env override -> sanitized local-part of the raw email -> the
    literal "unknown". The @domain portion of user.email is dropped before
    sanitizing (PII-minimize) — only the local-part seeds the slug. A
    malformed value with no `@` passes through unchanged and is sanitized
    as-is."""
    override = os.environ.get("COORDINATOR_CONTRIBUTOR", "")
    if override:
        c = override
    else:
        raw = get_raw_email()
        local_part = raw.split("@", 1)[0]
        c = sanitize_slug(local_part)

    if not c:
        c = "unknown"
    return _tail_slug(c)


def compute_contributor_live() -> str:
    """Port of cs_compute_contributor_live — contributor slug without a registry
    read AND without the process-lifetime cache added for
    ``compute_contributor()``'s fallback rung: always spawns
    `git config user.email` fresh. Resolution order, first hit wins: the
    COORDINATOR_CONTRIBUTOR env var, then the sanitized local-part of git
    user.email, then the literal "unknown".
    """
    return _resolve_contributor_from_email(_git_user_email_uncached)


def compute_contributor() -> str:
    """Port of cs_compute_contributor — the coordinator contributor slug, always lowercase.

    Resolution order, first hit wins: the COORDINATOR_CONTRIBUTOR env var, then
    the machine-local registry key coordinator.contributor_slug, then a
    process-lifetime-cached git-user-email resolution (see
    ``_git_user_email_for_non_live``/``reset_git_user_email_cache``), then the
    literal "unknown". Registry-preferring canonical resolver — mirrors
    compute_machine's shape exactly. The fallback rung intentionally does NOT
    call ``compute_contributor_live()`` — that function must stay spawn-fresh
    every call (the `_live` contract); this rung instead shares
    ``_resolve_contributor_from_email``'s sanitization pipeline against the
    cached raw-email source.
    """
    override = os.environ.get("COORDINATOR_CONTRIBUTOR", "")
    if override:
        c = override
    else:
        c = _registry_get("coordinator.contributor_slug")
        if not c:
            c = _resolve_contributor_from_email(_git_user_email_for_non_live)

    if not c:
        c = "unknown"
    return _tail_slug(c)


def main(argv: Optional[list] = None) -> int:  # pragma: no cover — manual smoke aid
    """Manual smoke entry point: print all four resolved values."""
    print(f"machine: {compute_machine()}")
    print(f"machine_live: {compute_machine_live()}")
    print(f"contributor: {compute_contributor()}")
    print(f"contributor_live: {compute_contributor_live()}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
