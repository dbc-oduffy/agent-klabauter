"""machine_local_impl_resolve — single canonical settings-home-first resolver
for the on-disk `_machine_local.py` reader path (and its sibling
`machine-local` CLI forwarder path).

Purpose: 7 call sites across `coordinator/bin/` and `coordinator/bin/lib/`
independently hand-rolled a byte-identical `_claude_home()` +
`_machine_local_impl()` pair that joined `<claude_home>/bin/_machine_local.py`
UNCONDITIONALLY — no settings-home rung at all. That directly violates DR-210
Amendment 2026-07-24 ("coordinator resolves nothing through `~/.claude/bin`")
and, worse, is drift-prone: independently-maintained copies of the same
two-line join is exactly the duplication class that let 456 call sites miss a
caller sweep on 2026-07-22 (see coordinator-content-repo CLAUDE.local.md § Repo-specific
gotchas). This module is the resolver the seven callers now delegate to:
`coordinator-doc-new`, `coordinator-lesson-add`, `cross-repo-memo`,
`cli_shared.py`, `coordinator_registry.py`, `cc_invoke.py`,
`resolve-repo-path.py`.

``claude_home()`` additionally inlines the ``CLAUDE_CONFIG_DIR`` rung that
``coordinator_core._settings_home.claude_config_dir()`` established (added
2026-08-08, DR seam: ``CLAUDE_CONFIG_DIR`` is the harness's own env var naming
the config directory itself, ahead of this fleet's own ``CLAUDE_HOME``
invention naming its parent). This module cannot import ``_settings_home``
— it must stay import-free of `coordinator_core` for its six `bin/` callers'
standalone use — so the rung is duplicated inline here, following this
module's own established precedent of already inlining the ``CLAUDE_HOME``
chain for that same self-containment reason. Keep ``claude_home()`` in step
by hand with ``claude_config_dir()`` whenever its precedence changes.

One deliberate exception inlines this same ladder rather than importing this
module, for the same self-contained/no-recursion reason — keep it in sync
by hand when this module's precedence rule changes:
  - `coordinator/bin/machine-local` (its own docstring gives the recursion
    rationale: engine-root resolution itself shells out to machine-local, so
    a trampoline that imports this module here would recurse). This
    exception was not originally listed here, which is how its inline copy
    drifted from this ladder (dropped the `CLAUDE_HOME` rung) unnoticed
    until a review caught it — now corrected and listed.

Resolution order (settings-home FIRST, mirror LAST — mirrors
`coordinator_core.pyresolve._machine_local_impl()`, the pre-existing correct
ladder this module generalizes into a reusable, importable form):
  1. `<env_override>` (default `MACHINE_LOCAL_IMPL`) — test-isolation escape
     hatch, honoured byte-identically to every caller's pre-existing contract.
  2. `<settings-home>/bin/_machine_local.py` — canonical home (DR-071/072).
  3. `<claude_home>/bin/_machine_local.py` — retired compat mirror, kept as a
     last-resort fallback only (never removed — DR-210 Amendment retires the
     mirror as a RESOLUTION-ORDER concern, not an existence concern).

Negative-spec: does NOT remove, neuter, or stop-populating the mirror rung —
callers on a machine where settings-home is somehow absent/incomplete must
still resolve via the mirror. This module changes precedence only.

Spec backlink: this repo's own state/audits/2026-07-25-claude-bin-mirror-read-
  rungs.md (work-list); coordinator-content-repo state/audits/2026-07-24-claude-bin-compat-
  mirror-binding-audit.md (VERDICT: HAS-BINDINGS); docs/decisions/
  DR-210-agent-klabauter-native-tooling-ownership-strangler.md Amendment 2026-07-24
  ("resolves nothing through ~/.claude/bin").

``registry_dir()``/``registry_get()`` (added for the "root rung 2 stops
spawning" chunk) extend this module's by-hand-parity obligation to a third
pair, alongside ``claude_home``/``settings_home`` above: they are a
spawn-free, direct-``tomllib`` port of
``coordinator_core.machine_resolver.registry_dir``/``registry_get``, pinned
to that oracle by this module's own ``test_machine_local_registry_reader_
parity.py`` for every case EXCEPT the divergences enumerated below — this is
NOT a blanket byte-for-byte parity claim. Three divergences are ACCEPTED and
do not fall under that parity obligation:
  1. Fallback base is ``CLAUDE_HOME or HOME or USERPROFILE or
     expanduser("~")`` here, vs. ``CLAUDE_HOME`` else ``Path.home()`` there —
     under MSYS, ``HOME`` and ``USERPROFILE`` can differ. (Inherited from
     this module's pre-existing ``settings_home()`` above, not introduced by
     ``registry_dir``/``registry_get``.)
  2. ``_settings_home`` raises ``ValueError`` (via ``_require_rooted``) on a
     cwd-relative ``COORDINATOR_SETTINGS_HOME``/``CLAUDE_HOME`` override;
     this module accepts one silently. (Same inheritance as #1.)
  3. ``registry_get`` repairs an MSYS/Cygwin mount-form return value
     (``/<drive>/...`` -> ``<drive>:/...``) on BOTH the env-override rung and the
     file-read rung, byte-equivalently to
     ``coordinator_core._settings_home.native_path_form``; the oracle
     ``machine_resolver.registry_get`` does no normalization anywhere in its
     body and returns such a value raw — normalization is a caller
     responsibility there. This is a DELIBERATE divergence, not an oversight:
     this module's callers are `coordinator/bin/` CLIs whose CLI-spawn
     fallback rung already returned normalized values, so normalizing here
     removes a latent inconsistency at that seam rather than introducing one.
     This module cannot import ``coordinator_core._settings_home`` (see HARD
     CONSTRAINT below), so the repair is inlined here, following the same
     by-hand-parity precedent as ``claude_home``/``settings_home``. The
     collector's own 2026-08-16 "REPOS.* LADDER-LOSS FIX" note documents why a stored
     backslash form is a real, live value on this box that must not be
     silently dropped. Pinned (not merely documented) by
     ``test_registry_get_repairs_msys_mount_form_for_repos_key``, which
     asserts both ``mlir.registry_get`` returns the repaired native form AND
     ``machine_resolver.registry_get`` returns the raw stored value —
     i.e. it asserts ``mine != theirs`` for this exact case, so the
     divergence cannot silently drift back into unintended parity or
     unintended non-parity.

HARD CONSTRAINT: this module MUST NOT import ``coordinator_core``, directly
or under a ``try/except ImportError`` guard — a guarded import makes
resolution depend on ``sys.path`` state, so two otherwise-identical boxes
could silently resolve differently with no signal. ``registry_get``/
``registry_dir`` therefore reimplement the direct-``tomllib`` read rather
than delegating to ``coordinator_core.machine_resolver``.

``read_key()`` is the in-process form of ``machine-local get``: unlike
``registry_get`` it asks the reader's own ``resolve_one``, so it keeps the
``repos.*`` ladder and ``${other.key}`` expansion, and it tells a broken
registry apart from an unset key. ``write_key()`` is the in-process form of
``machine-local set``, through the reader's own writer and write lock.
"""
from __future__ import annotations

import os
import re


def claude_home() -> str:
    """Return the ``~/.claude`` root, honouring ``CLAUDE_CONFIG_DIR`` (the
    harness's own env var naming the config directory itself) ahead of
    ``CLAUDE_HOME`` (this fleet's own invention naming its *parent*, per
    Convention A), for test isolation and to keep this module's resolution
    in step with the canonical
    ``coordinator_core._settings_home.claude_config_dir()`` seam.

    Precedence mirrors ``claude_config_dir()`` exactly: ``CLAUDE_CONFIG_DIR``
    is returned unchanged (it already names the ``.claude`` dir itself);
    else ``CLAUDE_HOME`` is a HOME substitute and CLAUDE_HOME plus ``.claude``
    is returned (Convention A — the same convention
    ``check_install_singularity._claude_base_dir()`` enforces). This module
    cannot import that seam (see module docstring — the whole point of this
    file is to stay importable by scripts that never establish
    ``coordinator_core`` on ``sys.path``), so the rung is duplicated inline
    here, matching this module's own existing precedent of inlining the
    ``CLAUDE_HOME`` chain for the same self-containment reason. Keep this in
    step by hand with ``claude_config_dir()`` when its precedence changes."""
    config_dir_override = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir_override:
        return config_dir_override
    override = os.environ.get("CLAUDE_HOME")
    if override:
        return os.path.join(override, ".claude")
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".claude")


def settings_home() -> str:
    """Return the coordinator settings-home root, honouring
    ``COORDINATOR_SETTINGS_HOME`` first and falling back to
    ``${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings`` (the legacy
    ``.coordinator-claude-settings`` while only that exists).

    NOTE: the fallback base is ``CLAUDE_HOME or HOME or USERPROFILE or
    expanduser("~")`` directly — NOT
    ``claude_home()`` (which itself appends ``/.claude``). Using
    ``claude_home()`` here would nest settings-home one level too deep
    (``~/.claude/.agent-coordinator-settings`` instead of the canonical
    ``~/.agent-coordinator-settings``) — mirrors every existing correct
    inline copy of this ladder (`cc_invoke.py::_resolve_agent_klabauter_root`'s inline
    settings-home block).

    Inlined rather than importing ``coordinator_core._settings_home`` —
    mirrors `cc_invoke.py::_resolve_agent_klabauter_root`'s documented rationale
    ("kept inline here for the same single-file-module reason
    `_machine_local.py` documents — no cross-file import hack across the
    source/install-tree split"): this module lives in `coordinator/bin/lib/`
    and must stay importable by scripts that never establish `coordinator_core`
    on `sys.path`.
    """
    home = (
        os.environ.get("CLAUDE_HOME")
        or os.environ.get("HOME")
        or os.environ.get("USERPROFILE")
        or os.path.expanduser("~")
    )
    new = os.path.join(home, ".agent-coordinator-settings")
    legacy = os.path.join(home, ".coordinator-claude-settings")
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override and not (
        os.path.exists(new)
        and os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(legacy))
    ):
        return override
    return legacy if os.path.exists(legacy) and not os.path.exists(new) else new


def machine_local_impl_path(env_override: "str | None" = "MACHINE_LOCAL_IMPL") -> str:
    override = os.environ.get(env_override) if env_override else None
    if override:
        return override
    settings_home_impl = os.path.join(settings_home(), "bin", "_machine_local.py")
    if os.path.exists(settings_home_impl):
        return settings_home_impl
    return os.path.join(claude_home(), "bin", "_machine_local.py")


def _load_resolver(reader: str) -> "object | None":
    """A fresh module of the reader file, or None when it cannot be loaded or has no `resolve_one`."""
    import importlib.util

    try:
        spec = importlib.util.spec_from_file_location("_machine_local_in_process", reader)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except (Exception, SystemExit):  # the reader exits at import on a version-guard trip
        return None
    return module if hasattr(module, "resolve_one") else None


def read_registry_key(key, reader, exe, timeout, run, **run_kwargs) -> "tuple[int, str, str]":
    """`<reader> get <key>` as ``(rc, stdout, stderr)``, answered in-process by the reader's own code.

    ``exe`` is a zero-argument callable naming the interpreter; it and ``run`` are used only when the
    reader file cannot be loaded or has no ``resolve_one``, and their errors propagate. On a nonzero
    ``rc`` stdout is empty. The reader file and registry files are read on every call.
    ``timeout`` bounds only a started reader; in-process, the reader's ``_SCAN_BUDGET_S`` bounds its
    repo scan and nothing bounds a stalled file read.
    """
    module = _load_resolver(str(reader))
    if module is None:
        done = run([exe(), str(reader), "get", key], capture_output=True, text=True, timeout=timeout,
                   **run_kwargs)
        return done.returncode, done.stdout or "", done.stderr or ""
    # Only the reader's own CLI entry arms the repo-scan limit.
    if hasattr(module, "_scan_budget_s") and hasattr(module, "_SCAN_BUDGET_S"):
        module._scan_budget_s = module._SCAN_BUDGET_S
    try:
        rc, value = module.resolve_one(key, layers=None)
        dead = getattr(module, "_dead_repo_path", None)
        if rc == 0 and value is not None and dead is not None and dead(key, value):
            return 1, "", f"machine-local: {key} is registered as {value!r}, which is not a directory\n"
    except (Exception, SystemExit):  # a malformed registry file exits inside the read
        return 2, "", f"machine-local: registry read failed for key '{key}'\n"
    if rc == 0 and value is not None:
        return 0, f"{value}\n", ""
    if rc == 1 or rc == 0:
        return 1, "", f"machine-local: key '{key}' not found in registry\n"
    return rc, "", f"{value}\n"


def windows_cmd_first_candidates(bases: "list[str]") -> "list[str]":
    if os.name == "nt":
        candidates: "list[str]" = []
        for base in bases:
            candidates.extend([base + ".cmd", base])
        return candidates
    return bases


def machine_local_bin_candidates() -> list[str]:
    bases = [
        os.path.join(settings_home(), "bin", "machine-local"),
        os.path.join(claude_home(), "bin", "machine-local"),
    ]
    return windows_cmd_first_candidates(bases)


def registry_dir() -> str:
    """Resolve the machine-local registry directory — spawn-free, no
    ``coordinator_core`` import (see module docstring's HARD CONSTRAINT).

    ``MACHINE_LOCAL_REGISTRY_DIR`` env override first (test isolation),
    else ``<settings_home()>/machine-local``. MUST call this module's own
    ``settings_home()`` above rather than re-deriving the
    ``COORDINATOR_SETTINGS_HOME or <fallback>`` chain inline — mirrors
    ``coordinator_core.machine_resolver.registry_dir`` +
    ``_settings_home.machine_local_dir``.
    """
    override = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    if override:
        return override
    return os.path.join(settings_home(), "machine-local")


def _native_path_form(raw: str) -> str:
    """Byte-equivalent inline port of
    ``coordinator_core._settings_home.native_path_form`` — the MSYS/Cygwin
    mount-form repair (``/<drive>/...`` -> ``<drive>:/...``), gated to ``os.name ==
    "nt"``. This module cannot import that seam (see module docstring's HARD
    CONSTRAINT), so the repair is duplicated here under the same
    by-hand-parity obligation ``claude_home``/``settings_home`` already
    carry. NOT a general path canonicalizer: resolves nothing, expands
    nothing, strips no trailing separator — the sole transform is the
    mount-form repair."""
    s = str(raw)
    if os.name != "nt":
        return s
    m = re.match(r"^/(?:cygdrive/)?([A-Za-z])(/.*)?$", s)
    if m:
        return m.group(1).upper() + ":" + (m.group(2) or "/")
    return s


def _env_override_key(key: str) -> str:
    return "MACHINE_LOCAL_" + key.upper().replace(".", "_")


def _load_toml_raw(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            import tomli as _tomllib  # type: ignore[no-redef]
        except ImportError:
            return {}
    try:
        with open(path, "rb") as f:
            return _tomllib.load(f)
    except Exception:  # noqa: BLE001 — faithful catch-all; malformed registry degrades to "not found"
        return {}


def _load_toml_flat(path: str) -> dict:
    return _flatten_registry_table(_load_toml_raw(path))


def _flatten_concern(concern: str, data: dict, prefix: "str | None" = None) -> dict:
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


def _non_empty(flat: dict, key: str) -> "str | None":
    if key not in flat:
        return None
    val = flat[key]
    if isinstance(val, list):
        val = "\n".join(str(i) for i in val)
    return str(val) or None


def _flatten_registry_table(data: dict, prefix: str = "") -> dict:
    out: dict = {}
    for k, v in data.items():
        if k in ("schema", "concerns"):
            continue
        full = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten_registry_table(v, prefix=f"{full}."))
        else:
            out[full] = v
    return out


def registry_get(key: str) -> "str | None":
    """Resolve a dotted registry key, or ``None`` if unresolved — spawn-free,
    no ``coordinator_core`` import (see module docstring's HARD CONSTRAINT).

    Resolution order: ``MACHINE_LOCAL_<KEY>`` env override (``"MACHINE_LOCAL_"
    + key.upper().replace(".", "_")``) -> ``<c>.local.toml`` -> ``<c>.toml``
    (``<c>`` a concern in registry.toml ``concerns``; registry keys under a
    concern prefix never resolve) -> ``registry.local.toml`` ->
    ``registry.toml``, each loaded via ``tomllib``/``tomli`` and flattened to
    dotted keys. Empty string is NOT-FOUND (falls through to the next rung).
    A list value joins with ``"\\n"``. A malformed or absent file degrades to
    ``{}``, never raises. Mirrors
    ``coordinator_core.machine_resolver.registry_get`` for every case EXCEPT
    the NORMALIZATION divergence below — NOT a blanket byte-for-byte parity
    claim — pinned by this module's own
    ``test_machine_local_registry_reader_parity.py``.

    NORMALIZATION (deliberate divergence from the oracle — see module
    docstring's "Three divergences ... ACCEPTED" list, item 3): for a
    ``repos.*``-shaped key whose stored value carries an MSYS/Cygwin mount
    form, the return value is repaired to native drive form via
    ``_native_path_form`` before returning, on both the env-override rung and
    the file-read rung. The oracle does not do this."""
    env_override = os.environ.get(_env_override_key(key))
    if env_override:
        return _native_path_form(env_override)

    reg_dir = registry_dir()
    registry = _load_toml_raw(os.path.join(reg_dir, "registry.toml"))
    concerns = registry.get("concerns", [])
    concerns = [str(c) for c in concerns] if isinstance(concerns, list) else []

    first_seg = key.split(".")[0]
    if first_seg in concerns:
        for fname in (f"{first_seg}.local.toml", f"{first_seg}.toml"):
            flat = _flatten_concern(first_seg, _load_toml_raw(os.path.join(reg_dir, fname)))
            found = _non_empty(flat, key)
            if found is not None:
                return _native_path_form(found)
    if first_seg.lower() in {c.lower() for c in concerns}:
        return None

    flat = _load_toml_flat(os.path.join(reg_dir, "registry.local.toml"))
    found = _non_empty(flat, key)
    if found is None:
        found = _non_empty(_flatten_registry_table(registry), key)
    return _native_path_form(found) if found is not None else None


def _load_reader(home: "str | None", impl: "str | None", name: str):
    """The reader module, loaded fresh: ``impl``, else ``<home>``'s, else the resolved one."""
    import importlib.util

    if impl is None:
        impl = machine_local_impl_path() if home is None else os.path.join(home, "bin", "_machine_local.py")
    spec = importlib.util.spec_from_file_location(name, impl)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_key(key: str, value: str, home: "str | None" = None, impl: "str | None" = None) -> "tuple[int, str]":
    """``machine-local set <key> <value>`` in-process, as ``(rc, error)``.

    Loads ``impl`` when given, else the reader ``read_key`` would load, and runs
    its ``cmd_set`` under its own registry write lock. rc 0 is written (error
    ""); any other rc is not, with a non-empty error. rc 2 covers a held lock, a
    malformed registry, a reader that cannot load, and no ``tomllib``. Never
    raises, never spawns the reader, never redirects stdout or stderr.
    """
    said: "list[str]" = []

    def _capture(*args, **_kwargs) -> None:
        said.append(" ".join(str(a) for a in args))

    try:
        try:
            import tomllib  # noqa: F401
        except ImportError:
            return 2, f"writing {key!r} needs Python 3.11+"

        import argparse

        mod = _load_reader(home, impl, "_machine_local_write_key")
        mod.print = _capture
        with mod._registry_write_lock():
            rc = mod.cmd_set(argparse.Namespace(
                key=key, value=value, concern=None, write_global=False, dry_run=False))
    except SystemExit as exc:
        said.append(str(exc.code))
        return 2, "\n".join(said)
    except Exception as exc:  # noqa: BLE001 - the contract is "never raises"
        said.append(f"{type(exc).__name__}: {exc}")
        return 2, "\n".join(said)
    if rc == 0:
        return 0, ""
    return rc, "\n".join(said) or f"writing {key!r}: reader returned {rc!r}"


def read_key(key: str, home: "str | None" = None) -> "tuple[int, str, str]":
    """``machine-local get <key>`` in-process, as ``(rc, value, error)``.

    Loads ``<home>/bin/_machine_local.py`` when ``home`` is given, else
    ``machine_local_impl_path()``, fresh on each call, and asks its
    ``resolve_one``. The registry dir comes from the environment. rc 0 is a hit
    (value stripped); rc 1 is unset (error "") or a ``repos.*`` directory that is
    gone (error non-empty); rc 2 or higher means the reader could not answer and
    must never be treated as unset. Never raises, never spawns the reader, never
    redirects stdout or stderr. Without ``tomllib`` the reader cannot load, and
    ``_scan_key`` answers from the registry files instead.
    """
    try:
        try:
            import tomllib  # noqa: F401
        except ImportError:
            return _scan_key(key)

        mod = _load_reader(home, None, "_machine_local_read_key")
        rc, val = mod.resolve_one(key, layers=None)
        if rc == mod.EXIT_NOT_FOUND:
            return 1, "", ""
        if rc != mod.EXIT_OK:
            return rc, "", str(val)
        # An installed reader older than the check has no such function; its `get` answers the hit.
        dead = getattr(mod, "_dead_repo_path", None)
        if dead is not None and dead(key, val):
            return 1, "", f"{key} is registered as {val!r}, which is not a directory"
        return 0, str(val).strip(), ""
    except SystemExit as exc:
        code = exc.code
        rc = code if isinstance(code, int) and code >= 2 else 2
        return rc, "", f"reading {key!r} from {registry_dir()}: reader exited with code {code!r}"
    except Exception as exc:  # noqa: BLE001 - the contract is "never raises"
        return 2, "", f"{type(exc).__name__}: {exc}"


_TOML_KEY_PART = r"""(?:"[^"\\]*"|'[^']*'|[A-Za-z0-9_-]+)"""
_TOML_KEY = rf"{_TOML_KEY_PART}(?:\s*\.\s*{_TOML_KEY_PART})*"
_TOML_HEADER_RE = re.compile(rf"^\s*\[\[?\s*({_TOML_KEY})\s*\]\]?\s*(?:#.*)?$")
_TOML_ASSIGN_RE = re.compile(rf"^\s*({_TOML_KEY})\s*=\s*(.*?)\s*$")
_TOML_STRING_RE = re.compile(r"""^(?:"((?:[^"\\]|\\["\\])*)"|'([^']*)')\s*(?:#.*)?$""")


def _toml_key_parts(expr: str) -> "list[str]":
    return [p[1:-1] if p[0] in "\"'" else p for p in re.findall(_TOML_KEY_PART, expr)]


def _scan_toml_string(lines: "list[str]", key: str) -> "tuple[int, str, str] | None":
    """``key``'s answer from one file's lines: None when absent, rc 2 on a shape the scan cannot read."""
    table: "list[str]" = []
    open_quote = ""
    for line in lines:
        if open_quote:
            if line.count(open_quote) % 2:
                open_quote = ""
            continue
        header = _TOML_HEADER_RE.match(line)
        if header:
            table = _toml_key_parts(header.group(1))
            continue
        assign = _TOML_ASSIGN_RE.match(line)
        if not assign:
            continue
        parts = _toml_key_parts(assign.group(1))
        full = ".".join(table + parts)
        value = assign.group(2)
        for quote in ('"""', "'''"):
            if value.count(quote) % 2:
                open_quote = quote
        if full != key:
            if key.startswith(full + ".") and value.startswith("{"):
                return 2, "", f"{key}: defined inside an inline table; needs Python 3.11+"
            continue
        string = _TOML_STRING_RE.match(value)
        if len(parts) != 1 or value.startswith(('"""', "'''")) or not string:
            return 2, "", f"{key}: not a one-line string scalar; needs Python 3.11+"
        basic, literal = string.group(1), string.group(2)
        found = literal if basic is None else re.sub(r'\\(["\\])', r"\1", basic)
        if "${" in found:
            return 2, "", f"{key}: a key reference needs Python 3.11+"
        return 0, found.strip(), ""
    return None


def _scan_key(key: str) -> "tuple[int, str, str]":
    """``read_key`` for an interpreter without ``tomllib``, where the reader exits at import."""
    first_seg = key.split(".")[0]
    if first_seg == "repos":
        return 2, "", f"{key}: repos.* keys need Python 3.11+"

    def _lines(name: str) -> "list[str]":
        try:
            with open(os.path.join(registry_dir(), name), encoding="utf-8") as fh:
                return fh.read().splitlines()
        except FileNotFoundError:
            return []

    registry = _lines("registry.toml")
    top: "list[str]" = []
    for line in registry:
        if _TOML_HEADER_RE.match(line):
            break
        if not line.lstrip().startswith("#"):
            top.append(line)
    text = "\n".join(top)
    if re.search(r"(?m)^\s*concerns\s*=", text):
        listed = re.search(r"(?m)^\s*concerns\s*=\s*\[([^\]]*)\]", text)
        if not listed:
            return 2, "", f"{key}: cannot read `concerns` in registry.toml; needs Python 3.11+"
        concerns = {a.lower() or b.lower() for a, b in re.findall(r""""([^"]*)"|'([^']*)'""", listed.group(1))}
        if first_seg.lower() in concerns:
            return 2, "", f"{key}: concern keys need Python 3.11+"

    for lines in (_lines("registry.local.toml"), registry):
        answer = _scan_toml_string(lines, key)
        if answer is not None:
            return answer
    if not os.environ.get("MACHINE_LOCAL_REGISTRY_DIR"):
        base = os.environ.get("CLAUDE_HOME") or os.path.expanduser("~")
        for name in (".agent-coordinator-settings", ".coordinator-claude-settings"):
            other = os.path.join(base, name, "machine-local")
            if os.path.realpath(other) == os.path.realpath(registry_dir()):
                continue
            for file_name in ("registry.local.toml", "registry.toml"):
                path = os.path.join(other, file_name)
                if not os.path.isfile(path):
                    continue
                with open(path, encoding="utf-8") as fh:
                    if _scan_toml_string(fh.read().splitlines(), key) is not None:
                        return 2, "", f"{key}: set only in {other}; needs Python 3.11+"
    value = os.environ.get(_env_override_key(key))
    if value is not None:
        return 0, value.strip(), ""
    return 1, "", ""


_CONTENT_ROOT_POINTER = ".coordinator-content-root"
_LEGACY_ROOT_POINTER = ".coordinator-content-root"  # private-name-ok: compat-fallback


def read_content_root_pointer() -> str:
    """The content-root pointer file's first non-empty value, "" when none.

    Spawn-free, no ``coordinator_core`` import. Order, mirroring
    ``coordinator_core.content_root.read_pointer_files``: the content-root name
    under ``<settings-home>/machine-local`` then ``<claude-home>`` (``~/.claude``),
    and only then the pre-rename name an un-migrated box still carries, in the
    same two locations.
    """
    home = os.environ.get("CLAUDE_HOME") or os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
    if not home:
        return ""
    for name in (_CONTENT_ROOT_POINTER, _LEGACY_ROOT_POINTER):
        candidates = [
            os.path.join(settings_home(), "machine-local", name),
            os.path.join(home, ".claude", name),
        ]
        for candidate in candidates:
            try:
                with open(candidate, encoding="utf-8") as fh:
                    value = fh.read().rstrip("\n")
            except OSError:
                continue
            if value:
                return value
    return ""
