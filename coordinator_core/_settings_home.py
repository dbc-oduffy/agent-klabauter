"""
coordinator_core._settings_home — bootstrap-safe settings-home resolver.

Purpose: resolve the coordinator settings home, mirroring the canonical
`coordinator-settings-home` precedence: COORDINATOR_SETTINGS_HOME, falling
back to CLAUDE_HOME, falling back to the platform home directory
(Path.home() — USERPROFILE on Windows, HOME or the passwd entry on POSIX),
with `.agent-coordinator-settings` appended to the latter two (the legacy
`.coordinator-claude-settings` when only that directory exists). A pure
env/home read with zero external calls, so it can be safely used on the
bootstrap path before PATH/CLI availability is guaranteed.

`Path.home()` — not a `$HOME` read — is load-bearing: `HOME` is a POSIX
convention that native Windows shells do not set, and a literal
`${CLAUDE_HOME:-$HOME}` transliteration resolves to the empty string there,
yielding a cwd-relative settings home. Prose that spelled this precedence in
bash form is what minted exactly that bug in two sibling resolvers; keep the
description in terms of what the code does.

Public surface (pinned contract — do not change without updating consumers):

    def home_dir() -> Path: ...
    def settings_home() -> Path: ...
    def settings_home_selection() -> SettingsHomeSelection: ...  # root + reason + drift note
    SETTINGS_DIR_NAME: str
    LEGACY_SETTINGS_DIR_NAME: str
    def default_settings_home(base: Path) -> Path: ...
    def migrate_legacy_settings_home(base: Path) -> dict: ...  # {state, action, retired_to}
    def settings_home_basename() -> str: ...
    def stale_legacy_override(override: str) -> Optional[Path]: ...  # census/uninstall/sandbox callers
    def warn_legacy_settings_home_beside_new() -> bool: ...
    def machine_local_dir() -> Path: ...
    def read_registry_dirs() -> list[Path]: ...  # canonical-first, legacy fallback
    def normalize_native_path(raw) -> Path: ...
    def native_path_form(raw: str) -> str: ...
    def legacy_machine_local_dir() -> Path: ...
    def check_machine_local_divergence() -> None: ...  # raises SettingsHomeDivergenceError
    class SettingsHomeDivergenceError(RuntimeError): ...
    def claude_config_dir() -> Path: ...
    def check_claude_config_divergence() -> None: ...  # raises ClaudeConfigDivergenceError
    class ClaudeConfigDivergenceError(RuntimeError): ...
    def settings_home_child_env(base_env) -> dict: ...
    FORBID_REAL_SETTINGS_HOME_ENV: str  # test-harness-only seam, see settings_home()
    class RealSettingsHomeLeakError(RuntimeError): ...

`settings_home_child_env()` (added 2026-08-16, pln-the-machine-local-registry-rea-50be37
§ C5) is the child-env propagation half of AC11: cockpit's finding is that a
resolver ladder tries the `coordinator-settings-home` CLI before its disk
fallback (~420ms once per process, upstream of every registry read). We may
not reorder that ladder (cross-language contract, DoE's call) — what agent-klabauter
owns is its OWN subprocess environment. Whoever spawns a fan-out resolves
settings-home once, cheaply, via this module's zero-external-call
`settings_home()`, and passes it to children via `settings_home_child_env()`
so a child hits rung 0 (`COORDINATOR_SETTINGS_HOME` already set) and never
invokes the CLI itself. The actual spawn seam that calls this is
`coordinator/bin/lib/cc_invoke.py` (`_build_subprocess_env` /
`child_env`) — see that module for the sys.path-injection wrapper a
bootstrap-phase caller needs before this package is importable.

`claude_config_dir()` (added 2026-08-08, CLAUDE_CONFIG_DIR resolution seam) closes a naming
mismatch, not a new resolver: `CLAUDE_HOME` is a coordinator invention naming the *parent* of
`.claude`; `CLAUDE_CONFIG_DIR` is the harness's own env var (in its env-passthrough allowlist,
54 references in the installed bundle) naming the config directory *itself*. Every existing
`<home>/.claude` call site — `home_dir() / ".claude"` and its hand-rolled equivalents — computes
the same directory `CLAUDE_CONFIG_DIR` names directly, so a caller that honours one convention
and ignores the other silently diverges the day both are set to different things. Route new
`<home>/.claude`-shaped call sites through `claude_config_dir()` instead of hand-rolling
`home_dir() / ".claude"`; call `check_claude_config_divergence()` from any caller in a position
to fail loud (mirrors `check_machine_local_divergence()`'s placement contract).

`home_dir()` (added 2026-07-29, home-resolution-lint bare_home_or_chain sweep) is the
CLAUDE_HOME-analog resolver (CLAUDE_HOME override, else the platform home via
`Path.home()`, which honours USERPROFILE on Windows) — this is the same computation
`settings_home()` already performs internally as its own private `_home_dir()`
helper, now exposed so coordinator_core callers that need the `~/.claude`-analog
home (not the settings home) can delegate here instead of hand-rolling their own
`CLAUDE_HOME or HOME` chain with no Windows rung. Not a new resolver — the algorithm
is unchanged; only its visibility widened.

Spec backlink: pln-repoint-coordinator-core-claud-56d805 § C1
Spec backlink: coordinator-content-repo:pln-relocate-durable-coordinator-s-d48415 § C1

Port of: settings-home.sh (DoE b644d5a9, 2026-07-22) — `_coordinator_settings_home`,
`_settings_home_realpath`, `_check_machine_local_divergence`. This module is the
Python-native mirror for agent-klabauter-resident callers.

Negative-spec:
  - NEVER shell out to `coordinator-settings-home` — this is the bootstrap-safe
    direct resolver; the whole point of this module is to stay subprocess-free.
  - NEVER call the `machine-local` CLI — general registry-key reads that want
    the CLI's rung-1 `MACHINE_LOCAL_REGISTRY_DIR` override are out of scope for
    this bootstrap-safe subset; that belongs to a separate `_machine_local.py`
    resolver, not this module.
  - `check_machine_local_divergence()` uses `Path.resolve()` (stdlib, symlink-
    and-`..`-safe) as the realpath equivalent — NOT a `python3 -c
    os.path.realpath` subprocess like the shell original's `_settings_home_realpath`,
    since this module is already pure-Python; there is no python3-absent fallback
    branch here (the shell original degrades to a literal-path lexical compare
    when python3 is missing — moot in a Python-resident caller, which by
    definition has Python).
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

FORBID_REAL_SETTINGS_HOME_ENV = "_COORDINATOR_TEST_FORBID_REAL_SETTINGS_HOME"

SETTINGS_DIR_NAME = ".agent-coordinator-settings"
LEGACY_SETTINGS_DIR_NAME = ".coordinator-claude-settings"
_CUTOVER_CHECK_COMMAND = "python3 -m coordinator_core.install.settings_home_cutover check"


class RealSettingsHomeLeakError(RuntimeError):
    pass


def _normalised(p: Path) -> Path:
    try:
        p = p.resolve()
    except OSError:
        pass
    return Path(os.path.normcase(str(p)))


def _forbidden_names(forbidden: str) -> list[str]:
    """The forbidden path plus, when it ends in either settings-dir name, its sibling under the other name."""
    out = [forbidden]
    p = Path(forbidden)
    leaf = os.path.normcase(p.name)
    for name, other in (
        (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME),
        (LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME),
    ):
        if leaf == os.path.normcase(name):
            out.append(str(p.with_name(other)))
    return out


def _is_within_forbidden(resolved: Path, forbidden: str) -> bool:
    """True when *resolved* is a forbidden real home (either settings-dir name) or any path beneath it."""
    home = _normalised(resolved)
    for candidate in _forbidden_names(forbidden):
        bad = _normalised(Path(candidate))
        if home == bad or home.is_relative_to(bad):
            return True
    return False


def _check_not_the_forbidden_real_home(resolved: Path) -> None:
    forbidden = os.environ.get(FORBID_REAL_SETTINGS_HOME_ENV)
    if not forbidden:
        return
    if not _is_within_forbidden(resolved, forbidden):
        return
    raise RealSettingsHomeLeakError(
        f"settings_home() resolved to this operator's REAL settings home "
        f"({resolved}) inside a pytest test not marked @pytest.mark.real_home. "
        "Refusing rather than risk another live-machine-config leak (see "
        "RealSettingsHomeLeakError's docstring). Either the test needs "
        "COORDINATOR_SETTINGS_HOME/HOME pointed at tmp_path, or -- if this is "
        "a deliberate live oracle -- mark it real_home (and, if it writes, "
        "real_machine_mutation too)."
    )


def doubled_claude_home_parent(raw: str) -> Optional[str]:
    """Return the parent of *raw* when it ends in a ``.claude`` segment, else None.

    The single normalisation for the CLAUDE_HOME-ends-in-``.claude`` test:
    trailing separators of either kind are ignored, both ``/`` and ``\\`` split
    segments, and the leaf compares case-insensitively (``.CLAUDE`` is the same
    directory on macOS and Windows). The parent may be ``""`` (bare ``.claude``),
    so test the result with ``is not None``, never truthiness.
    """
    if not raw:
        return None
    trimmed = raw.rstrip("/\\")
    cut = max(trimmed.rfind("/"), trimmed.rfind("\\"))
    if trimmed[cut + 1 :].casefold() != ".claude":
        return None
    return trimmed[:cut] if cut > 0 else trimmed[: cut + 1]


def is_doubled_claude_home(raw: str) -> bool:
    """True when *raw* ends in a ``.claude`` segment (see `doubled_claude_home_parent`).

    The non-raising form, for callers whose contract is a finding, a boolean, or
    an exit code rather than a ValueError.
    """
    return doubled_claude_home_parent(raw) is not None


def reject_doubled_claude_home(var: str, raw: str) -> None:
    """Raise ValueError when *raw* already ends in a ``.claude`` segment.

    `CLAUDE_HOME` names the *parent* of `.claude` — every resolver in the
    tri-plane appends the `.claude` segment itself. A caller that passes
    `$HOME/.claude` therefore resolves to `$HOME/.claude/.claude/...`, which is
    a real, writable path on any machine whose `~/.claude/.claude` already
    exists: the receipt splits in two, the canonical one stops being updated,
    and every gating reader that consults it reports PENDING forever. That is
    not a hypothetical — it happened on a live install box and went unseen
    because the resolver's "fail loud on a missing parent" safeguard only fires
    when the doubled directory does *not* exist.

    `basename == ".claude"` is unambiguously that mistake and never a
    legitimate value, so it is checked here rather than warned about in prose:
    coordinator-claude's `commands/install.md` currently carries a hand-written
    warning about exactly this footgun, and a warning in one repo is not a
    guard. Call this from every seam that accepts a CLAUDE_HOME-analog value —
    env override or op param alike.

    Callers whose contract is a finding, a boolean, or an exit code rather than
    a raise use `is_doubled_claude_home` / `doubled_claude_home_parent`; never
    hand-roll the suffix test.
    """
    parent = doubled_claude_home_parent(raw)
    if parent is None:
        return
    raise ValueError(
        f"{var} must name the home directory, not the .claude directory; "
        f"got {raw!r}. The '.claude' segment is appended by the resolver"
        + (f" — pass {parent!r}." if parent else ".")
    )


def _require_rooted(var: str, raw: str) -> Path:
    p = Path(raw)
    if not (p.is_absolute() or p.root):
        raise ValueError(
            f"{var} must be an absolute path; got {raw!r}. "
            "(On Windows, a drive letter alone is insufficient — use 'C:\\...' form.)"
        )
    return p


def _home_dir() -> Path:
    """Resolve the $HOME analog: CLAUDE_HOME if set, else the platform home."""
    claude_home = os.environ.get("CLAUDE_HOME")
    if claude_home:
        reject_doubled_claude_home("CLAUDE_HOME", claude_home)
        return _require_rooted("CLAUDE_HOME", claude_home)
    return Path.home()


def home_dir() -> Path:
    """Public CLAUDE_HOME-analog resolver — see module docstring "Public surface".

    Delegate here instead of hand-rolling ``os.environ.get("CLAUDE_HOME") or
    os.environ.get("HOME") or ...`` at a new call site: that shape is exactly the
    ``bare_home_or_chain`` lint's target (no Windows rung, degrades to a
    cwd-relative path when only USERPROFILE is set). This function's fallback is
    ``Path.home()``, which already honours USERPROFILE.
    """
    return _home_dir()


_LEGACY_FALLBACK_WARNED: set[str] = set()


def default_settings_home(base: Path) -> Path:
    """`<base>/.agent-coordinator-settings` if it exists, else the legacy directory if it exists, else the new one.

    No spawn, no memo of the answer, at most two stats: a long-lived process
    re-resolves after a box moves. The legacy-only fallback keeps an unmigrated
    box available and prints one stderr line per process per base; the
    installer's `migrate_legacy_settings_home` moves the box to the new name.
    """
    new = base / SETTINGS_DIR_NAME
    if new.exists():
        return new
    legacy = base / LEGACY_SETTINGS_DIR_NAME
    if legacy.exists():
        key = str(legacy)
        if key not in _LEGACY_FALLBACK_WARNED:
            _LEGACY_FALLBACK_WARNED.add(key)
            print(
                f"coordinator: settings home is still the legacy {legacy}; "
                f"run coordinator-install to migrate it to {new}",
                file=sys.stderr,
            )
        return legacy
    return new


def _is_link(path: Path) -> bool:
    """Whether *path* is a symlink or, on Windows, a junction."""
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(str(path)))


def _link_legacy_to_new(legacy: Path, new: Path) -> None:
    if _is_windows():
        import _winapi  # type: ignore[import-not-found]

        _winapi.CreateJunction(str(new), str(legacy))
    else:
        os.symlink(SETTINGS_DIR_NAME, str(legacy), target_is_directory=True)


def migrate_legacy_settings_home(base: Path) -> dict:
    """Move `<base>/.coordinator-claude-settings` to the new name and leave a compat link at the legacy name.

    Returns `{state, action, retired_to}` (plus `link_error` when the link step failed after the move):
      new-only / absent -> no legacy entry; action `none`.
      legacy-link       -> the legacy name already links somewhere; action `none`.
      legacy-only       -> real legacy dir renamed to the new name, legacy name linked to it.
      both-present      -> (an empty new dir is removed first and the legacy-only path runs) real legacy dir renamed to `<legacy>.retired-<UTC ts>`, legacy name linked to the new dir.
    Never deletes: a retired directory keeps its content.
    """
    from datetime import datetime, timezone

    new = base / SETTINGS_DIR_NAME
    legacy = base / LEGACY_SETTINGS_DIR_NAME
    result: dict = {"state": "new-only", "action": "none", "retired_to": None}
    if not os.path.lexists(legacy):
        if not os.path.lexists(new):
            result["state"] = "absent"
        return result
    if _is_link(legacy):
        result["state"] = "legacy-link"
        return result
    if not legacy.is_dir():
        result["state"] = "legacy-not-a-directory"
        return result
    if new.is_dir() and not _is_link(new) and not any(new.iterdir()):
        new.rmdir()
    if not os.path.lexists(new):
        os.rename(legacy, new)
        result.update(state="legacy-only", action="renamed-to-new-and-linked")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        retired = base / f"{LEGACY_SETTINGS_DIR_NAME}.retired-{stamp}"
        n = 1
        while os.path.lexists(retired):
            n += 1
            retired = base / f"{LEGACY_SETTINGS_DIR_NAME}.retired-{stamp}-{n}"
        os.rename(legacy, retired)
        result.update(state="both-present", action="retired-legacy-and-linked", retired_to=str(retired))
    try:
        _link_legacy_to_new(legacy, new)
    except (OSError, ImportError, AttributeError) as exc:
        result["link_error"] = str(exc)
    return result


def settings_home_basename() -> str:
    """Leaf name of the default settings home on this box (emitters print this, never a fixed name)."""
    return default_settings_home(_home_dir()).name


def _stale_legacy_override(override: str) -> Optional[Path]:
    """The new default when *override* lexically equals `<base>/<legacy>` and `<base>/<new>` exists, else None."""
    norm = os.path.normcase(os.path.normpath(override))
    if os.path.basename(norm) != os.path.normcase(LEGACY_SETTINGS_DIR_NAME):
        return None
    try:
        base = _home_dir()
    except ValueError:
        return None
    if norm != os.path.normcase(os.path.normpath(str(base / LEGACY_SETTINGS_DIR_NAME))):
        return None
    new = base / SETTINGS_DIR_NAME
    return new if new.exists() else None


stale_legacy_override = _stale_legacy_override


def classify_override(override: str) -> tuple[Optional[Path], str]:
    """``(canonical, reason)`` for a present ``COORDINATOR_SETTINGS_HOME`` value: the one classifier every helper uses.

    ``drift`` carries the canonical root; ``legacy-fallback`` (last segment is the legacy name, not drift) and
    ``override`` carry None. Pure: no rooted check, so a census of another process's value cannot raise.
    """
    canonical = _stale_legacy_override(override)
    if canonical is not None:
        return canonical, "drift"
    norm = os.path.normcase(os.path.normpath(override))
    if os.path.basename(norm) == os.path.normcase(LEGACY_SETTINGS_DIR_NAME):
        return None, "legacy-fallback"
    return None, "override"


def settings_home_under(base: Path) -> Path:
    """The `COORDINATOR_SETTINGS_HOME` override (a stale legacy default mapped to the new directory), else `default_settings_home(base)`.

    The leak guard and rooted check of `settings_home()` do not apply: measurement tools pass their own base.
    """
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override:
        return _stale_legacy_override(override) or Path(override)
    return default_settings_home(base)


def settings_home() -> Path:
    """Resolve the coordinator settings-home root via pure env/home precedence.

    Override: used verbatim, except an override equal to the legacy default
    while the new directory exists is the stale default and resolves to the
    new one. No override: `default_settings_home(<CLAUDE_HOME or platform home>)`.

    Under pytest, refuses (`RealSettingsHomeLeakError`) rather than return
    this operator's REAL settings home to a test that never declared it with
    `@pytest.mark.real_home` -- see that error's docstring and
    `FORBID_REAL_SETTINGS_HOME_ENV`. A no-op outside pytest: the env var this
    checks is set by nothing but `conftest.py::_quarantine_real_home`.
    """
    resolved = settings_home_selection().root
    _check_not_the_forbidden_real_home(resolved)
    return resolved


@dataclass(frozen=True)
class SettingsHomeSelection:
    """The settings-home root chosen, why, and any drift.

    ``reason`` is one of ``canonical`` (no override; the canonical directory, existing or the default for a
    fresh box), ``legacy-fallback`` (no override resolving to the legacy directory, or any override whose
    last segment is the legacy name and that did not resolve as drift, including one under another base), ``override`` (an explicit ``COORDINATOR_SETTINGS_HOME`` honoured verbatim)
    or ``drift`` (an inherited ``COORDINATOR_SETTINGS_HOME`` naming the legacy home while the canonical one
    exists; canonical chosen). ``env_value`` is the raw ``COORDINATOR_SETTINGS_HOME`` when set, else None.
    """

    root: Path
    reason: str
    env_value: Optional[str] = None

    @property
    def drift(self) -> bool:
        return self.reason == "drift"

    @property
    def note(self) -> str:
        """One-line, human-readable form: the root, the reason, and the env value on drift or override."""
        base = f"settings-home root={self.root} reason={self.reason}"
        if self.reason == "drift":
            return (
                f"{base}; drift: COORDINATOR_SETTINGS_HOME={self.env_value!r} names the legacy "
                f"settings home, the canonical home was used instead"
            )
        if self.reason == "override":
            return f"{base}; COORDINATOR_SETTINGS_HOME={self.env_value!r} honoured as an explicit override"
        return base


def settings_home_selection() -> SettingsHomeSelection:
    """Resolve the settings home like `settings_home()` and report why that root was chosen.

    An override equal to the legacy default while the canonical directory exists is inherited drift and
    resolves to canonical. Any other override, an isolated or private home included, is kept verbatim and
    reported as ``override``. No leak guard here: `settings_home()` applies it.
    """
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override:
        rooted = _require_rooted("COORDINATOR_SETTINGS_HOME", override)
        canonical, reason = classify_override(override)
        return SettingsHomeSelection(canonical or rooted, reason, override)
    root = default_settings_home(_home_dir())
    reason = "legacy-fallback" if root.name == LEGACY_SETTINGS_DIR_NAME else "canonical"
    return SettingsHomeSelection(root, reason, None)


def settings_home_child_env(base_env: dict) -> dict:
    """Return a copy of `base_env` with COORDINATOR_SETTINGS_HOME set to the
    resolved settings-home root, UNLESS `base_env` already carries the key.

    AC11: the propagation half of "resolve settings-home once per process
    tree and inherit it downward" — see module docstring's public-surface
    entry for this function. `settings_home()` performs zero external calls,
    so this is cheap to call fresh on every spawn; there is nothing to cache
    and therefore nothing that can go stale across a long-lived warm engine
    or EM session ("re-derive per op-dispatch, not per process" holds
    trivially — every call re-derives, there is no per-process memo).

    Precedence, load-bearing: an explicitly-set child value (a
    differently-rooted tenant, a test harness redirecting it, a deliberately-
    scoped operator shell) is NEVER overwritten. This only fills a gap the
    child env does not already carry — the wrong-root failure mode Anti-scope
    refuses for a persisted variable applies just as much to an overwritten
    child-env one. The one exception is inherited drift: a value naming the
    legacy settings home while the canonical home exists is replaced by the
    canonical root (see `settings_home_child_env_with_selection`).
    """
    return settings_home_child_env_with_selection(base_env)[0]


def settings_home_child_env_with_selection(base_env: dict) -> tuple[dict, SettingsHomeSelection]:
    """`settings_home_child_env(base_env)` plus the selection that produced the child's home.

    A raw inherited legacy value with the canonical home present yields the canonical home and a
    ``drift`` selection (``env_value`` is the raw value); any other present value is kept as-is and
    reported with `classify_override`'s reason; an absent value is filled from `settings_home()`.
    """
    env = dict(base_env)
    raw = base_env.get("COORDINATOR_SETTINGS_HOME")
    if raw:
        rooted = _require_rooted("COORDINATOR_SETTINGS_HOME", raw)
        canonical, reason = classify_override(raw)
        if canonical is not None:
            env["COORDINATOR_SETTINGS_HOME"] = str(canonical)
        return env, SettingsHomeSelection(canonical or rooted, reason, raw)
    selection = settings_home_selection()
    settings_home()
    env["COORDINATOR_SETTINGS_HOME"] = str(selection.root)
    return env, selection


def machine_local_dir() -> Path:
    return settings_home() / "machine-local"


def read_registry_dirs() -> list[Path]:
    """Ordered machine-local registry dirs a per-key read tries: canonical first, legacy as fallback.

    `MACHINE_LOCAL_REGISTRY_DIR` set means exactly that one dir. Otherwise
    `<base>/.agent-coordinator-settings/machine-local`, then
    `<base>/.coordinator-claude-settings/machine-local`, with the active
    `machine_local_dir()` first when an override home makes it differ; entries
    are de-duplicated by normcase. Never `legacy_machine_local_dir()`
    (`~/.claude/machine-local`), a different layer.
    """
    override = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    if override:
        return [Path(override)]
    base = _home_dir()
    ordered = [
        machine_local_dir(),
        base / SETTINGS_DIR_NAME / "machine-local",
        base / LEGACY_SETTINGS_DIR_NAME / "machine-local",
    ]
    seen: set[str] = set()
    out: list[Path] = []
    for d in ordered:
        key = os.path.normcase(os.path.normpath(str(d)))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def resolve_machine_local_cli() -> Optional[str]:
    """Locate the `machine-local` CLI. Returns None only when it is genuinely
    absent from this box.

    PATH FIRST, THEN THE KNOWN INSTALL LOCATION. `/coordinator:install`
    Phase 3 deposits this CLI at `<settings-home>/bin/machine-local` and adds
    that directory to PATH via a shell-rc block -- which only takes effect in a
    shell started afterwards. In the session that just ran the install, and in
    any non-login shell (the ordinary shape for a container, a CI runner, or a
    hook), PATH does not carry it yet. A PATH-only probe therefore reported
    "machine-local not found" on boxes where the CLI was installed and working,
    and pointed the operator back at the install step that had already
    succeeded. Absence must mean absent, not not-yet-on-PATH.

    Windows names are probed alongside the POSIX one: the forwarder is
    installed as `.cmd` there, which `shutil.which` finds via PATHEXT but a
    bare-name existence check would not.

    ONE LADDER, NOT SEVEN. This consolidates what were seven hand-rolled
    probes across `ops/` with three different rung sets: four were PATH-only,
    `register_discovered_repos` skipped the settings-home rung outright, and
    only `detect_hardware` and `repo_bootstrap` carried the full ladder. Any
    new caller gets the whole ladder by construction.
    """
    import shutil

    found = shutil.which("machine-local")
    if found:
        return found
    names = ("machine-local", "machine-local.cmd", "machine-local.exe")
    roots = [settings_home() / "bin"]
    claude_home = os.environ.get("CLAUDE_HOME", "").strip()
    roots.append((Path(claude_home) if claude_home else home_dir()) / ".claude" / "bin")
    for root in roots:
        for name in names:
            candidate = root / name
            try:
                if (
                    os.name != "nt"
                    and candidate.is_file()
                    and os.access(candidate, os.X_OK)
                ):
                    return str(candidate)
                if os.name == "nt" and candidate.suffix and candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
    return None


def _is_windows() -> bool:
    """`os.name == "nt"`, behind a seam a test can patch WITHOUT patching
    `os.name` itself.

    The seam is not stylistic. `native_path_form`'s gate used to read `os.name`
    directly, and `coordinator_core.os` IS the `os` module, so the only way to
    exercise the Windows branch was
    `monkeypatch.setattr("coordinator_core._settings_home.os.name", "nt")` --
    which sets `os.name` for the WHOLE PROCESS. `pathlib` picks its flavour
    from `os.name` at call time, so while that patch was live every `Path(...)`
    anywhere in the interpreter tried to build a `WindowsPath`, and on POSIX
    that raises `NotImplementedError: cannot instantiate 'WindowsPath' on your
    system`. Ten test sites did it.

    The damage landed in pytest's own internals rather than in the tests, which
    is why it hid: `coordinator_core/tests/test_settings_home.py` reported
    "12 passed" AND an `INTERNALERROR`, and under `-n 2` it killed the xdist
    worker outright -- `assert not crashitem` in `dsession.worker_workerfinished`.
    A crashed worker means the run never prints its short test summary, so the
    documented `-n auto` fast tier could report a pass/fail COUNT and no list of
    which tests failed. Every full-suite run in this repo was losing its own
    failure list to a path-normalizing unit test.

    Patch THIS, never `os.name`.
    """
    return os.name == "nt"


def normalize_native_path(raw) -> Path:
    return Path(native_path_form(raw))


def native_path_form(raw: str) -> str:
    s = str(raw)
    if not _is_windows():
        return s
    m = re.match(r"^/(?:cygdrive/)?([A-Za-z])(/.*)?$", s)
    if m:
        return m.group(1).upper() + ":" + (m.group(2) or "/")
    return s


def legacy_machine_local_dir() -> Path:
    return _home_dir() / ".claude" / "machine-local"


def _is_absent_or_empty_husk(path: Path) -> bool:
    try:
        if not path.exists():
            return True
        return not any(path.iterdir())
    except OSError:
        return True


class SettingsHomeDivergenceError(RuntimeError):
    pass


def warn_legacy_settings_home_beside_new() -> bool:
    """Print one stderr line when a non-empty legacy settings dir sits beside the new one; return whether it did.

    A stale session can recreate the old folder; raising would stop
    `coordinator-settings-home` on the whole box, so this only reports and the
    resolver keeps returning the new directory. A legacy path that resolves to
    the new one is one home and stays silent.
    """
    try:
        base = _home_dir()
        new = base / SETTINGS_DIR_NAME
        legacy = base / LEGACY_SETTINGS_DIR_NAME
        if _is_absent_or_empty_husk(new) or _is_absent_or_empty_husk(legacy):
            return False
        if legacy.resolve() == new.resolve():
            return False
    except (OSError, ValueError):
        return False
    print(
        f"coordinator-settings-home: legacy {legacy} still holds content beside {new}; "
        f"resolving {new}. Run: {_CUTOVER_CHECK_COMMAND}",
        file=sys.stderr,
    )
    return True


def check_machine_local_divergence() -> None:
    """Fail loud if BOTH machine-local homes hold content AND their resolved paths differ.

    Safe (no-op, returns None) in all of:
      - Legacy ~/.claude/machine-local absent or an empty post-migration husk, OR
      - New <settings-home>/machine-local absent or an empty husk, OR
      - Both exist AND resolved paths are equal (compat symlink — NOT a
        second home).

    Raises `SettingsHomeDivergenceError` when both exist AND resolved paths
    diverge. Never silently picks one; the caller must run the migration
    (`coordinator/lib/migrate-substrate-to-settings-home.sh`) to resolve.

    CRITICAL: resolved-path comparison (not raw-path comparison) prevents a
    false positive on the compat layer — a symlink at
    ~/.claude/machine-local -> <settings-home>/machine-local resolves to the
    same path and MUST NOT raise.
    """
    warn_legacy_settings_home_beside_new()
    legacy = legacy_machine_local_dir()
    new = machine_local_dir()

    if _is_absent_or_empty_husk(legacy) or _is_absent_or_empty_husk(new):
        return

    resolved_legacy = legacy.resolve()
    resolved_new = new.resolve()

    if resolved_legacy != resolved_new:
        raise SettingsHomeDivergenceError(
            "coordinator-settings-home: DIVERGENT MACHINE-LOCAL HOMES — cannot safely resolve.\n\n"
            "Both ~/.claude/machine-local and <settings-home>/machine-local exist and point\n"
            "at different content homes. Reading from either risks using stale or incomplete\n"
            "registry data.\n\n"
            "Remediation — run the one-time migration to consolidate both homes:\n"
            "    coordinator/lib/migrate-substrate-to-settings-home.sh\n\n"
            "Or, if you know which home is authoritative, set COORDINATOR_SETTINGS_HOME to\n"
            "point at the desired settings home and then remove or symlink the other:\n"
            "    export COORDINATOR_SETTINGS_HOME=/path/to/settings-home\n\n"
            f"  Legacy resolved : {resolved_legacy}\n"
            f"  New    resolved : {resolved_new}"
        )


def claude_config_dir() -> Path:
    """Resolve the harness's own config-directory root.

    Precedence: `CLAUDE_CONFIG_DIR` (the harness's own env var, validated
    rooted via `_require_rooted` like every other override in this module),
    else `home_dir() / ".claude"` — the same computation every pre-existing
    `<home>/.claude` call site performs by hand. See module docstring's
    "Public surface" block for the naming distinction from `CLAUDE_HOME`.
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return _require_rooted("CLAUDE_CONFIG_DIR", override)
    return home_dir() / ".claude"


class ClaudeConfigDivergenceError(RuntimeError):
    """Raised when `CLAUDE_CONFIG_DIR` is set, resolves to a directory other
    than `home_dir() / ".claude"`, and BOTH hold content — the harness-vs-
    coordinator split-brain `claude_config_dir()` exists to close. Mirrors
    `SettingsHomeDivergenceError`'s fail-loud contract.
    """


def check_claude_config_divergence() -> None:
    """Fail loud if `CLAUDE_CONFIG_DIR` is set, resolves elsewhere than
    `home_dir() / ".claude"`, AND both hold content.

    Safe (no-op, returns None) in all of:
      - `CLAUDE_CONFIG_DIR` unset — `claude_config_dir()` falls back to the
        same default this function compares against, so there is nothing to
        diverge from.
      - Either side is absent or an empty post-migration husk.
      - Resolved paths are equal (e.g. a compat symlink, or `CLAUDE_CONFIG_DIR`
        pointed at `~/.claude` under a different spelling) — NOT a second home.

    Raises `ClaudeConfigDivergenceError` on genuine divergence. Never silently
    picks one: a hook or subprocess honouring the harness's `CLAUDE_CONFIG_DIR`
    while coordinator code reads `~/.claude` (or vice versa) is exactly the
    silent-mis-resolution failure mode this seam exists to close.
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if not override:
        return

    configured = _require_rooted("CLAUDE_CONFIG_DIR", override)
    default = home_dir() / ".claude"

    if _is_absent_or_empty_husk(configured) or _is_absent_or_empty_husk(default):
        return

    resolved_configured = configured.resolve()
    resolved_default = default.resolve()

    if resolved_configured != resolved_default:
        raise ClaudeConfigDivergenceError(
            "coordinator-settings-home: DIVERGENT CLAUDE CONFIG DIRS — cannot safely resolve.\n\n"
            "CLAUDE_CONFIG_DIR is set and resolves to a directory other than the\n"
            "CLAUDE_HOME-derived ~/.claude, and both hold content. Reading from either\n"
            "risks missing markers or caches the harness (honouring CLAUDE_CONFIG_DIR) or\n"
            "coordinator code (honouring CLAUDE_HOME) actually wrote.\n\n"
            "Remediation — pick one and align the other:\n"
            "  - If CLAUDE_CONFIG_DIR is authoritative, point CLAUDE_HOME at its parent\n"
            "    directory, or migrate the ~/.claude content into it, or\n"
            "  - Unset CLAUDE_CONFIG_DIR to use the CLAUDE_HOME-derived location.\n\n"
            f"  CLAUDE_CONFIG_DIR resolved : {resolved_configured}\n"
            f"  ~/.claude       resolved : {resolved_default}"
        )
