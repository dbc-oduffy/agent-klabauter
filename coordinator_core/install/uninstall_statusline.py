"""Full-remove leg: drop a ``statusLine`` in ``~/.claude/settings.json`` that points at the deleted settings-home ``bin/statusline``."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

from coordinator_core.install._shared import require_home
from coordinator_core.install.uninstall_legs import (
    DISPOSITION_DELIBERATE,
    DispositionRecord,
    UninstallDispositionReport,
    _atomic_write_text,
    render_disposition_report,
)
from coordinator_core.install.write_surface import WriteSurfaceEntry

_MODULE_NAME = "_setup_coordinator_install"


def _install_module() -> ModuleType:
    """``coordinator_install.py`` loaded by path, the way ``scripts/setup.py`` loads it, so the predicate has one definition."""
    if _MODULE_NAME in sys.modules:
        return sys.modules[_MODULE_NAME]
    script = Path(__file__).resolve().parents[2] / "coordinator" / "lib" / "install" / "coordinator_install.py"
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module  # invariant: the module's dataclasses resolve their module by name
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_MODULE_NAME, None)
        raise
    return module


def strip_status_line() -> bool:
    """Remove ``statusLine`` from ``<home>/.claude/settings.json`` when its command is a coordinator one
    (``coordinator_install._is_coordinator_status_line``). A foreign statusLine is left alone and reported
    as deliberately-not-reversed. Idempotent. Returns False only when settings.json cannot be read as a
    JSON object or rewritten (fail loud: nothing is rewritten)."""
    home = require_home("uninstall_statusline.strip_status_line")
    settings = Path(home) / ".claude" / "settings.json"
    if not settings.is_file():
        print(f"strip_status_line: {settings} absent; no statusLine to remove")
        return True
    try:
        doc = json.loads(settings.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("top level is not a JSON object")
    except (OSError, ValueError) as exc:
        print(f"strip_status_line: cannot read {settings} as a JSON object ({exc}); left untouched", file=sys.stderr)
        return False
    if "statusLine" not in doc:
        print(f"strip_status_line: {settings} has no statusLine")
        return True

    current = doc["statusLine"]
    command = current.get("command") if isinstance(current, dict) else None
    try:
        ours = isinstance(command, str) and bool(_install_module()._is_coordinator_status_line(command))
    except Exception as exc:
        print(f"strip_status_line: cannot load the coordinator statusLine predicate ({type(exc).__name__}: {exc})", file=sys.stderr)
        return False

    if not ours:
        entry = WriteSurfaceEntry(kind="structured-file-key", key=f"{settings}:statusLine")
        record = DispositionRecord(
            entry=entry,
            disposition=DISPOSITION_DELIBERATE,
            reason="statusLine.command is not a coordinator command (a foreign statusLine is the operator's, never removed)",
        )
        print(render_disposition_report(UninstallDispositionReport(records=(record,))))
        return True

    del doc["statusLine"]
    try:
        mode = settings.stat().st_mode & 0o777
        _atomic_write_text(settings, json.dumps(doc, indent=2) + "\n")
        os.chmod(settings, mode)
    except OSError as exc:
        print(f"strip_status_line: cannot rewrite {settings} ({exc})", file=sys.stderr)
        return False
    print(f"strip_status_line: removed statusLine.command under the settings home ({command}) from {settings}")
    return True
