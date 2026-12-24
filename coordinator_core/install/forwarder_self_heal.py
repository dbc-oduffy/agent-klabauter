"""
coordinator_core.install.forwarder_self_heal — missing-agent-forwarder self-heal.

Purpose: `coordinator_core.install.substrate.run()` (the full install
ceremony) is the only writer of `<settings-home>/bin/`'s agent/skill
bare-name forwarders, and nothing invokes it outside a human/CI-driven
`python3 -m coordinator_core.install.substrate` run. On a dev box that runs
the engine straight out of a live working tree, a CLI added to
`coordinator/bin/` therefore has NO installed forwarder until someone
remembers to re-run the installer by hand — which nobody does. Ten CLIs
(`percolate-push` among them) drifted this way with nothing catching it.

This module is the narrow fix: a cheap, silent, best-effort check — call it
every session boot — that closes ONLY the missing-forwarder gap and rewrites a
Python forwarder whose bytes differ from the current generator output
(`substrate._agent_forwarder_content`, rendered in process; native door images
are never compared), using the
exact same writer (`_write_agent_forwarder`, or `_cut_over_to_native_door`
for a door-eligible name) `substrate.py`'s own install path uses, so there
is no second, drift-prone forwarder-body implementation.
(`_write_agent_cmd_forwarder`, this module's former second writer, is
deleted -- 91771f631d, "the cmd forwarder dies": every name gets the
native door image or the bare-Python forwarder now, never a `.cmd`.)

Why not just invoke the full `substrate.run()` when a gap is detected
--------------------------------------------------------------------
Considered and rejected — but not for the reason this paragraph used to
give. It used to name a legacy `.coordinator-venv` HEALTH PROBE AND DELETE
plus a venv REBUILD (Step C10a-3,
`coordinator_core.install.ensure_venv.ensure_coordinator_venv`) as "the
decisive one" — that stopped being true once `run()` grew
`allow_venv_fallback: bool = False`
(docs/plans/2026-08-18-retire-coordinator-venv.md chunk C4, AC5). Step
C10a-3 is gated behind that flag (`substrate.py`, the `if not
allow_venv_fallback:` guard ahead of the venv-rebuild call): a default
`run()` prints "Step C10a-3 (venv rebuild) skipped" and returns without ever
reaching `ensure_coordinator_venv`. It is therefore NOT a reason to avoid
`run()` — only `--allow-venv-fallback` break-glass callers ever hit it, and
this module never passes that flag.

On 2026-08-30 an EM refused a PM-requested `install-substrate` run by
quoting this paragraph's old claim; the run turned out to be both safe and
necessary. See docs/plans/2026-08-18-retire-coordinator-venv.md.

The remaining reasons still stand on their own. `run()` bundles far more
than the forwarder loop: a hardware audit that spawns a subprocess and
writes `hardware.local.toml` (Step 3h), an `fnm` brew/curl third-party
installer step, and a hard requirement on `CLAUDE_PLUGIN_ROOT` for its
DoE-side surfaces that this module's forwarder-only concern needs no part
of, since `coordinator/bin/`/`coordinator/lib/` resolve off
`coordinator_core.engine_root.coordinator_engine_root()` alone. Any one of
those is enough reason for this module to stay narrow.

So: extract (`substrate._write_agent_helper_forwarders`, a pure refactor of
`substrate.py` Step 3b) rather than invoke the whole installer.

Concurrency
-----------
`_write_agent_forwarder` writes via a plain in-place `Path.write_text` —
not atomic-temp-and-rename — so two processes
writing the SAME destination concurrently can interleave and leave a
truncated/half-written file on disk. This module therefore:

  1. Computes the derived-vs-installed diff with NO lock held at all — pure
     `Path.iterdir()`/`Path.exists()` reads, cheap, and (by design) almost
     always empty, since forwarders only go missing when a new CLI lands in
     `coordinator/bin/`.
  2. Only when that diff is non-empty does it acquire
     `coordinator_core.locked_write.held_lock` on `<settings-home>/bin`
     (the existing cross-process advisory-lock primitive — see that
     module's docstring; never a bespoke lock) with a short timeout, so a
     dozen sessions racing a genuine gap serialise onto one writer instead
     of interleaving. A failure to acquire within the timeout degrades to
     doing nothing this session — the gap is re-detected (and likely
     already closed by the winner) next session.
  3. Re-checks each individual entry's existence AFTER acquiring the lock
     (double-checked) before writing it, so a session that lost the race
     to acquire does not redundantly rewrite a forwarder a concurrent
     winner already wrote.

Never blocks or fails a session: every resolution, permission, or IO step
is wrapped so any failure degrades to a silent no-op. Silent on success
too — this replaces a removed SessionStart warning, not a new one; see
`self_heal_forwarders`'s own docstring.

Spec backlink: cross-repo/inbox (percolate-push / ten-missing-forwarders
drift incident, 2026-08-14).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import traceback
from pathlib import Path
from typing import Optional

from coordinator_core.install import legacy_host_names
from coordinator_core.install.write_surface import (
    ShapedClause,
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="forwarder-self-heal",
    source_module="coordinator_core.install.forwarder_self_heal",
    clauses=(
        ShapedClause(
            discovered_by="_self_heal_forwarders_inner (diff against coordinator/bin/)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<settings_home>/bin/<name>",
                reason="missing agent/skill forwarder, native door image or bare-Python fallback",
            ),
        ),
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings_home>/bin/_native-forwarder-manifest.json",
                    reason="read-union-write: records which of clause 1's writes were native door images",
                ),
            ),
        ),
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings_home>/bin/coordinator-invoke.provenance.json.refresh-attempted",
                    reason="records the engine stamp a drifted door's one refresh was attempted for",
                ),
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings_home>/bin/coordinator-host-session.py",
                    reason="re-copied from the engine when its bytes differ",
                ),
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings_home>/bin/<retired host-session bridge scripts>",
                    reason="deleted when no live Codex session may still call them",
                ),
            ),
        ),
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings_home>/state/forwarder-self-heal-failures.jsonl",
                    reason="_record_failure: appends one JSON line describing a swallowed self-heal failure",
                ),
            ),
        ),
    ),
)

GENERATES = []


def self_heal_forwarders() -> None:
    import contextlib
    import io

    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            _self_heal_forwarders_inner()
    except Exception as exc:  # noqa: BLE001 -- the swallow IS the contract; see below
        _record_failure(exc, out.getvalue(), err.getvalue())
        return


_FAILURE_LEDGER_RELATIVE = ("state", "forwarder-self-heal-failures.jsonl")


def _record_failure(exc: BaseException, captured_stdout: str, captured_stderr: str) -> None:
    """Appends one JSON line describing a swallowed self-heal failure.

    WHY THIS EXISTS, AND WHY IT IS A FILE RATHER THAN A PRINT. The swallow
    above is deliberate and stays -- a session must not fail to start because
    a convenience refresh could not run, and the PM ruling this module
    implements ("don't warn about it, just install it") forbids putting the
    advisory back on the boot path. But silence-to-the-operator was
    implemented as silence-to-EVERYONE: the captured stdout/stderr was
    discarded and the exception dropped with a bare `return`, leaving a
    function that WRITES TO A SHARED INSTALL SURFACE and, on failure, leaves
    no evidence anywhere on the machine that it ran at all.

    That is not a hypothetical cost. On 2026-08-30 the installed door image
    at `<settings-home>/bin/` was replaced without its provenance sidecar or
    engine-root sidecar being updated alongside it -- a partial write of the
    exact shape a failure part-way through `door_install.install_door` would
    leave. Four separate instruments (both sidecars' mtimes, every session
    transcript on the box, and the NTFS USN journal) were unable to name the
    writer, because this path is the one door-touching caller on a session
    boot that produces no output, no log, and no exit code. The provenance
    defect itself is fixed elsewhere (`build.py :: write_provenance`'s
    `image_sha256`); this closes the attribution gap that made it
    unhuntable.

    Costs nothing on the clean path: no ledger write happens unless the work
    actually raised, which is the overwhelmingly common case's opposite. Any
    failure to write the ledger is itself swallowed -- an instrument that can
    fail a session boot is worse than no instrument.
    """
    import json
    import os
    import time

    try:
        from coordinator_core._settings_home import settings_home

        ledger = Path(settings_home()).joinpath(*_FAILURE_LEDGER_RELATIVE)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "pid": os.getpid(),
            "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID") or None,
            "cwd": os.getcwd(),
            "exception": repr(exc),
            "traceback": "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )[-4000:],
            "captured_stdout": captured_stdout[-2000:],
            "captured_stderr": captured_stderr[-2000:],
        }
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:  # noqa: BLE001 -- an instrument must never fail a boot
        return


def _retire_legacy_host_scripts(bin_dst: Path) -> "tuple[str, list[Path]]":
    """Delete the old-name scripts in `bin_dst` unless a live Codex session may still call them.

    Returns `("absent" | "kept" | "removed", paths)`: the files found, or the ones deleted.
    """
    found = legacy_host_names.installed_trio(bin_dst)
    if not found:
        return "absent", []
    if legacy_host_names.live_codex_sessions():
        return "kept", found
    removed = []
    for path in found:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            continue
    return "removed", removed


def _self_heal_forwarders_inner() -> None:
    from coordinator_core._settings_home import settings_home
    from coordinator_core.locked_write import LockTimeout, held_lock
    from coordinator_core.install.substrate import (
        _derive_agent_helper_target_map,
        _NO_LAUNCHER_FOR_THIS_NAME,
        _cut_over_to_native_door,
        _write_agent_forwarder,
        _union_native_forwarder_manifest,
    )
    from coordinator_core.engine_root import _load_shim, coordinator_engine_root_with_class

    _agent_klabauter_root_str, _resolution_class = coordinator_engine_root_with_class()
    if not _agent_klabauter_root_str:
        raise RuntimeError(_load_shim().unresolved_engine_message())
    agent_klabauter_root = Path(_agent_klabauter_root_str)
    agent_bin = agent_klabauter_root / "coordinator" / "bin"
    bin_dst = settings_home() / "bin"

    if not agent_bin.is_dir() or not bin_dst.is_dir():
        return

    target_map = _derive_agent_helper_target_map(agent_bin)
    if not target_map:
        return

    from coordinator_core.warm.engine_root import is_engine_root

    door_root = agent_klabauter_root if is_engine_root(agent_klabauter_root) else None
    target_map = _published_targets(target_map, door_root)

    missing: "dict[str, str]" = {
        name: target
        for name, target in _renamed_source_only_names(agent_bin, target_map).items()
        if not _installed_forwarder_present(bin_dst, name)
    }
    stale: "dict[str, str]" = {}
    for name, target in target_map.items():
        if not _installed_forwarder_present(bin_dst, name):
            missing[name] = target
        elif _python_forwarder_is_stale(bin_dst / name, name, target):
            stale[name] = target

    refresh = _door_refresh_names(bin_dst, door_root, target_map)
    stale_py = _stale_host_session_copy(bin_dst, agent_bin)
    legacy_scripts = legacy_host_names.installed_trio(bin_dst)

    if not missing and not stale and not refresh and stale_py is None and not legacy_scripts:
        return

    native_written: "set[str]" = set()
    try:
        with held_lock(bin_dst, holder_label="forwarder-self-heal", timeout=2.0):
            if refresh:
                _refresh_drifted_door(bin_dst, door_root, refresh, native_written)
            if stale_py is not None:
                _recopy_host_session(*stale_py)
            if legacy_scripts:
                _retire_legacy_host_scripts(bin_dst)
            for name, target in sorted(missing.items()):
                if _installed_forwarder_present(bin_dst, name):
                    continue
                if door_root is not None:
                    cutover = _cut_over_to_native_door(
                        name, bin_dst, False, engine_root=door_root
                    )
                    if cutover is _NO_LAUNCHER_FOR_THIS_NAME:
                        continue
                    if cutover is not None:
                        native_written.add(name)
                        continue
                bare = bin_dst / name
                if (
                    sys.platform == "win32"
                    and bare.exists()
                    and not _python_forwarder_is_stale(bare, name, target)
                ):
                    continue
                _write_agent_forwarder(name, bare, False, target=target)
            for name, target in sorted(stale.items()):
                if _python_forwarder_is_stale(bin_dst / name, name, target):
                    _write_agent_forwarder(name, bin_dst / name, False, target=target)
            _union_native_forwarder_manifest(bin_dst, native_written)
    except LockTimeout:
        return


def _published_targets(
    target_map: "dict[str, str]", door_root: "Optional[Path]",
) -> "dict[str, str]":
    """`target_map` with each publish-renamed name pointed at its published
    script (dropped on Windows, which gets no launcher for it), matching what
    the installer writes."""
    from coordinator_core.install import door_install

    root = door_root
    if root is None:
        from coordinator_core.install.engine_root_for_install import (
            resolve_engine_root_for_install,
        )

        root = resolve_engine_root_for_install().root
    if root is None:
        return target_map
    out: "dict[str, str]" = {}
    for name, target in target_map.items():
        published = door_install.renamed_script(root, name)
        if published is None:
            out[name] = target
        elif sys.platform != "win32":
            out[name] = published
    return out


def _renamed_source_only_names(
    agent_bin: Path, target_map: "dict[str, str]",
) -> "dict[str, str]":
    """Renamed names a dual-tree box's source checkout carries and the engine
    serving `target_map` carries only under the published spelling. Healed when
    missing, never stale-checked: the installer's live-tree leg owns their body."""
    from coordinator_core.engine_root import engine_source_root
    from coordinator_core.install import door_install

    source = engine_source_root()
    if sys.platform == "win32" or not source:
        return {}
    source_bin = Path(source) / "coordinator" / "bin"
    if not source_bin.is_dir():
        return {}
    from coordinator_core.install.substrate import _split_live_source_tree_map

    live_map, _ = _split_live_source_tree_map(Path(source), source_bin)
    engine_root = agent_bin.parents[1]
    return {
        name: published
        for name in live_map
        if name not in target_map
        and (published := door_install.renamed_script(engine_root, name))
    }


_HOST_SESSION_NAME = "coordinator-host-session"
_REFRESH_ATTEMPT_SUFFIX = ".refresh-attempted"


def _engine_stamp_text(door_root: Path) -> str:
    try:
        return (Path(door_root) / "coordinator_core" / "_engine_stamp").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _refresh_attempt_path(bin_dst: Path) -> Path:
    from coordinator_core.install.door_install import installed_provenance_path

    path = installed_provenance_path(bin_dst)
    return path.with_name(path.name + _REFRESH_ATTEMPT_SUFFIX)


def _door_refresh_names(bin_dst: Path, door_root: "Optional[Path]", target_map: "dict[str, str]") -> "list[str]":
    """The door-backed names to re-cut when the installed door's provenance
    engine stamp drifts from `door_root`'s and no refresh was attempted yet for
    that engine stamp; empty otherwise. One provenance read on the no-drift path."""
    if door_root is None:
        return []
    from coordinator_core.install.door_install import launcher_engine_stamp_drift
    from coordinator_core.install.substrate import _read_native_forwarder_manifest

    if launcher_engine_stamp_drift(bin_dst, door_root) is None:
        return []
    stamp = _engine_stamp_text(door_root)
    try:
        if _refresh_attempt_path(bin_dst).read_text(encoding="utf-8").strip() == stamp:
            return []
    except OSError:
        pass
    return sorted(n for n in _read_native_forwarder_manifest(bin_dst) if n in target_map)


def _refresh_drifted_door(bin_dst: Path, door_root: Path, names: "list[str]", native_written: "set[str]") -> None:
    """Re-cuts each name over to the native door once per engine stamp, records
    the attempted stamp, and prints one ADVISORY when the drift survives it."""
    from coordinator_core.install.door_install import install_door, launcher_engine_stamp_drift
    from coordinator_core.install.substrate import _NO_LAUNCHER_FOR_THIS_NAME, _cut_over_to_native_door

    try:
        _refresh_attempt_path(bin_dst).write_text(_engine_stamp_text(door_root) + "\n", encoding="utf-8")
    except OSError:
        pass
    # invariant: the image is installed once, not per name; each install starts it to probe it.
    try:
        source = install_door(bin_dst, door_root)
    except (Exception, SystemExit):  # noqa: BLE001 -- no image, so no name can be cut over
        names = []
    for name in names:
        try:
            cutover = _cut_over_to_native_door(name, bin_dst, False, engine_root=door_root, source=source)
        except (Exception, SystemExit):  # noqa: BLE001 -- a failed compile exits via SystemExit
            break
        if cutover is not _NO_LAUNCHER_FOR_THIS_NAME and cutover is not None:
            native_written.add(name)
    still = launcher_engine_stamp_drift(bin_dst, door_root)
    if still:
        print(
            f"[ADVISORY] door still {still} after one refresh -- replace with: "
            f"{sys.executable} {Path(door_root) / 'scripts' / 'setup.py'}",
            file=sys.__stderr__ or sys.stderr,
        )


def _stale_host_session_copy(bin_dst: Path, agent_bin: Path) -> "Optional[tuple[Path, Path]]":
    """`(installed, engine)` when an installed `coordinator-host-session.py`
    differs byte-for-byte from the engine's; None when absent or equal."""
    installed = bin_dst / (_HOST_SESSION_NAME + ".py")
    engine = agent_bin / (_HOST_SESSION_NAME + ".py")
    try:
        if installed.read_bytes() == engine.read_bytes():
            return None
    except OSError:
        return None
    return installed, engine


def _recopy_host_session(installed: Path, engine: Path) -> None:
    try:
        shutil.copyfile(engine, installed)
    except OSError:
        pass


_FORWARDER_SECOND_LINE = b"# coordinator-claude bin forwarder for "
_ENV_SHEBANG = b"#!/usr/bin/env python3"
# Windows renders a drive-letter pin, an absolute path too.
_DRIVE_SHEBANG = re.compile(rb"#![A-Za-z]:[\\/]")


def _shebang_is_stale(actual: bytes, expected: bytes) -> bool:
    """A pinned shebang from another existing interpreter is current, so two
    interpreters never rewrite each other's forwarders; the env form is stale
    only when the renderer would pin, and a pinned path is stale once gone."""
    if actual == expected:
        return False
    if actual == _ENV_SHEBANG:
        return expected != _ENV_SHEBANG
    if not (actual.startswith(b"#!/") or _DRIVE_SHEBANG.match(actual)):
        return True
    try:
        return not Path(os.fsdecode(actual[2:])).exists()
    except (ValueError, OSError):
        return True


def _python_forwarder_is_stale(path: Path, name: str, target: str) -> bool:
    """True iff `path` is a Python forwarder this installer wrote whose body
    (every byte after the shebang) differs from `_agent_forwarder_content`, or
    whose shebang `_shebang_is_stale` rejects. A file without the forwarder's
    second line (a native door image, a foreign file) is never stale."""
    from coordinator_core.install.substrate import _agent_forwarder_content

    expected = _agent_forwarder_content(name, target).encode("utf-8")
    try:
        with path.open("rb") as fh:
            actual = fh.read(2 * len(expected) + 2).replace(b"\r\n", b"\n")
    except OSError:
        return False
    a_first, _, a_rest = actual.partition(b"\n")
    e_first, _, e_rest = expected.partition(b"\n")
    if not a_rest.startswith(_FORWARDER_SECOND_LINE):
        return False
    return a_rest != e_rest or _shebang_is_stale(a_first, e_first)


def _installed_forwarder_present(bin_dst: Path, name: str) -> bool:
    from coordinator_core.install.door_install import named_forwarder_path

    if sys.platform == "win32":
        return named_forwarder_path(bin_dst, name).exists()
    return named_forwarder_path(bin_dst, name).exists() or (bin_dst / name).exists()
