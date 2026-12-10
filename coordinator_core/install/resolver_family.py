"""Pure-stat checker for the settings-home resolver family and its remedy command.

Names every (name, form) a settings-home ``bin`` directory must hold; spawns nothing.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

_WINDOWS_FORMS: tuple = ("", ".cmd", ".exe")
_POSIX_FORMS: tuple = ("",)

# invariant: platform-localize ships `.py` + `.cmd` and no bare file; requiring it would fail every install.
_FORMS_WITHOUT_BARE: frozenset = frozenset({"platform-localize"})


@dataclass(frozen=True)
class MissingForm:
    """One absent form: ``name`` + ``form`` suffix ("" , ".cmd" or ".exe") and its expected ``path``."""

    name: str
    form: str
    path: Path


def REQUIRED_FORMS(is_windows: bool) -> tuple:  # noqa: N802
    """Suffixes every served name must have: ("", ".cmd", ".exe") on Windows, ("",) on POSIX."""
    return _WINDOWS_FORMS if is_windows else _POSIX_FORMS


def required_forms_for(name: str, is_windows: bool) -> tuple:
    """``REQUIRED_FORMS`` minus the bare form for names that ship no bare file, and minus ``.exe`` for exec-shaped names."""
    from coordinator_core.install import door_install

    forms = REQUIRED_FORMS(is_windows)
    if name in _FORMS_WITHOUT_BARE:
        forms = tuple(f for f in forms if f != "")
    # Windows has no exec: an .exe forwarder would put a process between the shell and claude.exe
    # (state/apm-rulings/2026-12-10-claude-author-exe-forwarder.md).
    if name in door_install._EXEC_SHAPED_NAMES:
        forms = tuple(f for f in forms if f != ".exe")
    return forms


def reserved_names() -> frozenset:
    """The reserved agent-helper names, read from ``substrate._AGENT_HELPER_RESERVED_NAMES``."""
    from coordinator_core.install import substrate

    return frozenset(substrate._AGENT_HELPER_RESERVED_NAMES)


def expected_names(
    engine_root: Optional[Path], names: Optional[Iterable[str]] = None
) -> frozenset:
    """``names`` (default: every reserved name) narrowed to what ``engine_root`` serves.

    A name the engine does not serve has its ``.exe`` retired by design, so it is not
    expected. With no engine root, or one that is not a stamped engine root, nothing is
    narrowed.
    """
    pool = frozenset(reserved_names() if names is None else names)
    if engine_root is None:
        return pool
    from coordinator_core.install import door_install
    from coordinator_core.warm.engine_root import is_engine_root

    if not is_engine_root(Path(engine_root)):
        return pool
    return frozenset(
        n for n in pool if door_install.engine_carries_entrypoint_script(Path(engine_root), n)
    )


def missing_forms(
    bin_dir: Path, names: Iterable[str], *, is_windows: bool
) -> "list[MissingForm]":
    """Every (name, form) under ``bin_dir`` that is absent, sorted by name then form.

    Uses ``Path.exists`` only; a POSIX host checks the bare form alone.
    """
    bin_dir = Path(bin_dir)
    out: "list[MissingForm]" = []
    for name in sorted(set(names)):
        for form in required_forms_for(name, is_windows):
            path = bin_dir / f"{name}{form}"
            if not path.exists():
                out.append(MissingForm(name=name, form=form, path=path))
    return out


def _quote_if_spaced(value: object) -> str:
    """Double-quote a path containing whitespace; valid in POSIX shells, cmd and PowerShell."""
    text = str(value)
    return f'"{text}"' if any(c.isspace() for c in text) else text


def remedy_command(engine_root: Optional[Path]) -> str:
    """The command that rewrites the family: ``<python> -m coordinator_core.install.substrate --engine-root <root>``.

    With ``engine_root`` None the placeholder ``<path-to-engine-root>`` is used and the
    string says the engine root is unresolved.
    """
    base = f"{_quote_if_spaced(sys.executable)} -m coordinator_core.install.substrate --engine-root"
    if engine_root is None:
        return f"{base} <path-to-engine-root> (engine root unresolved)"
    return f"{base} {_quote_if_spaced(engine_root)}"


class ResolverLauncherMissing(RuntimeError):
    """Typed infrastructure refusal: required launcher files are absent from the settings-home ``bin``.

    ``missing`` lists every absent (name, form); ``remedy`` is the install command. The message
    names each absent path and the remedy, so a caller reports one infrastructure fault.
    """

    kind = "infrastructure_refusal"
    reason = "missing_launcher"
    selection_note = ""

    def __init__(self, missing: "list[MissingForm]", remedy: str) -> None:
        self.missing = list(missing)
        self.remedy = remedy
        paths = ", ".join(str(m.path) for m in self.missing)
        super().__init__(f"settings-home launcher missing: {paths}. Remedy: {remedy}")

    def as_record(self) -> dict:
        """JSON-safe form: ``kind``, ``reason``, ``launchers`` (name+form+path each) and ``remedy``."""
        return {
            "kind": self.kind,
            "reason": self.reason,
            "launchers": [
                {"name": m.name, "form": m.form, "path": str(m.path)} for m in self.missing
            ],
            "remedy": self.remedy,
            "settings_home_selection": self.selection_note,
            "process_home": _own_process_home(),
            "message": str(self),
        }


def _own_process_home() -> "list[dict]":
    """The refusing process's `process_home_census` row: its door path, raw inherited home, effective home and sidecar."""
    import os

    from coordinator_core._settings_home import settings_home_selection
    from coordinator_core.warm.door import build as door_build

    sidecar = settings_home_selection().root / "bin" / door_build.SIDECAR_FILENAME
    return process_home_census(
        [
            {
                "label": "self",
                "door_path": sys.argv[0] if sys.argv else "",
                "raw_home": os.environ.get("COORDINATOR_SETTINGS_HOME"),
                "sidecar": sidecar,
            }
        ]
    )


def launcher_refusal(
    bin_dir: Path,
    names: Iterable[str],
    *,
    is_windows: bool,
    engine_root: Optional[Path],
    note: str = "",
) -> "Optional[ResolverLauncherMissing]":
    """The typed refusal for ``names`` absent from ``bin_dir``, or None when every required form is present.

    ``note`` (from ``selection_note()``) is carried on the record as ``settings_home_selection``.
    """
    missing = missing_forms(bin_dir, names, is_windows=is_windows)
    if not missing:
        return None
    exc = ResolverLauncherMissing(missing, remedy_command(engine_root))
    exc.selection_note = note
    return exc


def selection_note() -> str:
    """The settings-home root the resolver lookup and install target, its reason and any drift note."""
    from coordinator_core._settings_home import settings_home_selection

    return settings_home_selection().note


@dataclass(frozen=True)
class ProcessHomeRecord:
    """One client or worker process: its door path, raw inherited home, effective home and sidecar.

    Each field is recorded from that process alone; nothing is inferred from a hash another
    process shares. ``attribution`` is ``drift`` (raw legacy value, canonical present),
    ``override`` (explicit raw value kept), ``unset`` (no raw value) or ``legacy-fallback``.
    """

    label: str
    door_path: str
    raw_home: Optional[str]
    effective_home: str
    attribution: str
    sidecar: str

    def as_record(self) -> dict:
        """JSON-safe dict of the six fields."""
        return {
            "label": self.label,
            "door_path": self.door_path,
            "raw_home": self.raw_home,
            "effective_home": self.effective_home,
            "attribution": self.attribution,
            "sidecar": self.sidecar,
        }


def process_home_record(
    label: str,
    *,
    door_path: object,
    raw_home: Optional[str],
    sidecar: object = "",
) -> ProcessHomeRecord:
    """Record one process's door path and home, effective home derived per `settings_home_child_env` rules.

    Read-only: a legacy ``raw_home`` with the canonical home present yields the canonical root
    (``drift``); any other raw value is kept (``override``); an absent value is the selected
    home of this process (``unset``).
    """
    from coordinator_core import _settings_home as sh

    if raw_home:
        canonical, attribution = sh.classify_override(raw_home)
        effective = str(canonical or Path(raw_home))
    else:
        effective, attribution = str(sh.settings_home_selection().root), "unset"
    return ProcessHomeRecord(
        label=label,
        door_path=str(door_path),
        raw_home=raw_home or None,
        effective_home=effective,
        attribution=attribution,
        sidecar=str(sidecar),
    )


def process_home_census(processes: Iterable[dict]) -> "list[dict]":
    """One `ProcessHomeRecord.as_record()` per process dict (``label``, ``door_path``, ``raw_home``, ``sidecar``).

    Records are produced independently per process, in input order.
    """
    return [
        process_home_record(
            str(p.get("label", "")),
            door_path=p.get("door_path", ""),
            raw_home=p.get("raw_home"),
            sidecar=p.get("sidecar", ""),
        ).as_record()
        for p in processes
    ]


def _psutil_process(pid: int) -> "Optional[object]":
    """The psutil handle for ``pid``, or None when psutil is absent or the process is gone."""
    try:
        import psutil

        return psutil.Process(pid)
    except Exception:
        return None


def process_observation(label: str, proc, *, env: "Optional[dict[str, str]]" = None, sidecar: object = "") -> dict:
    """One observed process: pid, birth time, resolved command (basename only, never argv), image, and its `ProcessHomeRecord` fields.

    ``proc`` is a psutil process; every field is read from that process alone. An unreadable
    environment leaves ``raw_home`` None with ``environ_readable`` False (never inferred from
    the observer's own environment). ``env`` stands in for the process environment (tests).
    """
    import datetime
    import os

    def safe(fn, default=None) -> object:
        try:
            return fn()
        except Exception:
            return default

    environ = env if env is not None else safe(proc.environ)
    cmdline = safe(proc.cmdline, []) or []
    created = safe(proc.create_time)
    record = process_home_record(
        label,
        door_path=cmdline[1] if len(cmdline) > 1 and cmdline[0] else (cmdline[0] if cmdline else ""),
        raw_home=(environ or {}).get("COORDINATOR_SETTINGS_HOME"),
        sidecar=sidecar,
    ).as_record()
    record.update(
        pid=proc.pid,
        birth_time=datetime.datetime.fromtimestamp(created, datetime.timezone.utc).isoformat() if created else None,
        command=os.path.basename(cmdline[0]) if cmdline and cmdline[0] else None,
        image=safe(proc.exe),
        environ_readable=environ is not None,
    )
    return record


def observed_process_census(env: "Optional[dict[str, str]]" = None) -> "list[dict]":
    """Per-process home census: this process, its parent (the client) and each child (a worker).

    Each record carries pid, birth time, resolved command, image, door path, raw home, effective
    home and attribution, read from that process; an unreadable process is reported with
    ``environ_readable`` False rather than skipped. Falls back to this process alone, from
    ``env``/``sys.argv``, when psutil is unavailable. Read-only.
    """
    import os

    from coordinator_core import _settings_home as sh

    from coordinator_core.warm.door import build as door_build

    sidecar = sh.settings_home_selection().root / "bin" / door_build.SIDECAR_FILENAME
    me = _psutil_process(os.getpid())
    if me is None:
        return process_home_census(
            [{"label": "this-process", "door_path": sys.argv[0] if sys.argv else "",
              "raw_home": (os.environ if env is None else env).get("COORDINATOR_SETTINGS_HOME"),
              "sidecar": sidecar}]
        )
    records = [process_observation("this-process", me, env=env, sidecar=sidecar)]
    try:
        parent = me.parent()
    except Exception:
        parent = None
    if parent is not None:
        records.append(process_observation("client", parent, sidecar=sidecar))
    try:
        children = me.children(recursive=False)
    except Exception:
        children = []
    for child in children:
        records.append(process_observation("worker", child, sidecar=sidecar))
    return records


def _norm_entry(entry: str) -> str:
    import os

    return os.path.normcase(os.path.normpath(entry)) if entry else entry


def child_path_report(
    path_value: Optional[str],
    *,
    canonical_home: Path,
    legacy_home: Path,
) -> dict:
    """Report a child's effective PATH against the canonical and legacy settings-home ``bin`` directories.

    Returns ``entries``, ``canonical_bin``/``legacy_bin`` (path, ``on_path`` and ``index``) and
    ``findings``: ``legacy-bin-only`` when the legacy ``bin`` is on PATH and the canonical one is
    not, ``canonical-after-legacy`` when both are present and legacy comes first. Read-only.
    """
    import os

    entries = [e for e in (path_value or "").split(os.pathsep) if e]
    normalized = [_norm_entry(e) for e in entries]

    def locate(home: Path) -> dict:
        target = home / "bin"
        key = _norm_entry(str(target))
        idx = normalized.index(key) if key in normalized else None
        return {"path": str(target), "on_path": idx is not None, "index": idx}

    canonical = locate(canonical_home)
    legacy = locate(legacy_home)
    findings: "list[str]" = []
    if legacy["on_path"] and not canonical["on_path"]:
        findings.append("legacy-bin-only")
    elif legacy["on_path"] and canonical["on_path"] and legacy["index"] < canonical["index"]:
        findings.append("canonical-after-legacy")
    return {
        "entries": entries,
        "canonical_bin": canonical,
        "legacy_bin": legacy,
        "findings": findings,
    }


ASSEMBLE_ENTRY_POINTS: "tuple[str, ...]" = ("baton-assemble", "workstream-complete-assemble")


def assemble_entry_point_lines(env: "Optional[dict[str, str]]" = None) -> "list[str]":
    """One ``assemble entry`` line per assemble entry point: what bare and ``.exe`` resolve to on the child PATH.

    Each line names the resolved command (or ``unresolved``), its image (real path), and the PID and birth time of
    the observing process. Read-only; resolves through ``shutil.which`` on ``env['PATH']`` and launches nothing.
    """
    import datetime
    import os
    import shutil

    env = dict(os.environ if env is None else env)
    path = env.get("PATH", "")
    me = _psutil_process(os.getpid())
    try:
        born = datetime.datetime.fromtimestamp(me.create_time(), datetime.timezone.utc).isoformat() if me else None
    except Exception:
        born = None
    lines = []
    for name in ASSEMBLE_ENTRY_POINTS:
        for form in (name, name + ".exe"):
            found = shutil.which(form, path=path)
            image = os.path.realpath(found) if found else None
            lines.append(
                f"assemble entry {form}: command={found or 'unresolved'} image={image or 'none'} "
                f"pid={os.getpid()} born={born}"
            )
    return lines


def child_path_census_lines(env: "Optional[dict[str, str]]" = None) -> "list[str]":
    """Check-only census lines: this process's effective child PATH report and its home record.

    One ``child PATH`` line per canonical/legacy ``bin`` (on-path state and index), one
    ``finding:`` line per typed finding (``legacy-bin-only`` ...), and one ``process home``
    line from `process_home_census`. Read-only; callers print the lines.
    """
    import os

    from coordinator_core import _settings_home as sh

    env = dict(os.environ if env is None else env)
    canonical = sh.settings_home_selection().root
    legacy = canonical.parent / sh.LEGACY_SETTINGS_DIR_NAME
    report = child_path_report(env.get("PATH"), canonical_home=canonical, legacy_home=legacy)
    lines = [
        f"child PATH {label}-bin {report[key]['path']}: "
        f"{'on PATH index ' + str(report[key]['index']) if report[key]['on_path'] else 'absent'}"
        for label, key in (("canonical", "canonical_bin"), ("legacy", "legacy_bin"))
    ]
    lines.extend(f"child PATH finding: {f}" for f in report["findings"])
    lines.extend(assemble_entry_point_lines(env))
    for rec in observed_process_census(env):
        lines.append(
            f"process home {rec['label']}: pid={rec.get('pid')} born={rec.get('birth_time')} "
            f"raw={rec['raw_home']} effective={rec['effective_home']} "
            f"attribution={rec['attribution']} door={rec['door_path']} "
            f"command={rec.get('command')} image={rec.get('image')}"
        )
    return lines


def install_bin_dir() -> Path:
    """``<chosen settings home>/bin``: the directory the resolver family installs into and the tool gate reads."""
    from coordinator_core._settings_home import settings_home

    return settings_home() / "bin"
