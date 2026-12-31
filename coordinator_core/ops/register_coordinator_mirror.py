"""
coordinator_core.ops.register_coordinator_mirror — DOE-PORT, variant #1 — pristine, no
registered op.

Purpose: idempotently register the coordinator plugin in
`registry.local.toml::plugin.mirrors.agent-coordinator`. The coordinator plugin's live
install IS the canonical source (~/.claude/) — no inward propagation step is needed.
Registering this structural fact lets bin/check-plugin-drift.sh surface it as
`n/a-by-design` rather than treating it as an unchecked entry.

Spec: example-retrieval-repo archive/specs/2026-05/2026-05-21-plugin-source-live-mirror-doctrine.md § Chunk 5 / AC-7
Port of: register-coordinator-mirror.sh (DoE 6fb5fb37, 2026-07-22)

Division of labor (DR-047 — DoE owns contract, agent-klabauter owns engine): the DoE-side
trampoline resolves the DoE-local "coordinator live path" fact (via
`resolve-coordinator-clone.sh --for-content`, with a `claude-home plugins` fallback —
both DoE-specific path computations this engine-tree module has no business
duplicating) and threads it in via `--live-path`; this module owns only the
idempotent atomic TOML-section write, which is pure and portable. The registry path
itself (`registry.local.toml` under the machine-local settings-home dir) IS resolved
natively here via `coordinator_core._settings_home.machine_local_dir()` — the bash
oracle shelled out to the `claude-home machine-local` CLI to get the identical value;
this module reuses the bootstrap-safe pure resolver the CLI itself is built on instead
of re-spawning a subprocess for a value obtainable in-process (confirmed byte-identical
output during the port's parity check).

Negative-spec:
    - Does NOT resolve the coordinator live path itself — that is a DoE-side concern
      (script-relative resolver lookup + claude-home-plugins fallback) threaded in via
      `--live-path`. A caller that omits `--live-path` gets a fail-loud usage error, not
      a silently-wrong registration (the bash oracle's fallback lived in the .sh; the
      analogous fallback for a DIRECT caller of this module — no DoE trampoline in the
      loop — is out of scope for a pristine, unregistered op).
    - Never overwrites a value under the current key and never touches the retired
      `plugin.mirrors.coordinator-claude` key; each of its values is copied once, while the
      current key lacks that field.
    - Reproduces the bash oracle's `--check-only` arg-parsing looseness verbatim: any
      argv token other than the recognized flags is silently ignored, not rejected
      (the oracle only ever inspected its literal `$1` for the `--check-only` string
      and dropped everything else on the floor — this is not a bug to "fix" mid-port).
"""


from __future__ import annotations

GENERATES = []

import os
import sys
import tomllib
from pathlib import Path
from typing import List, Optional

from coordinator_core._settings_home import machine_local_dir
from coordinator_core.install.plugin_root_trust import is_retired_market_path
from coordinator_core.machine_resolver import _flatten, expand_keyref, load_flat_registry_file

_PROG = "register-coordinator-mirror.sh"
_KEY = "plugin.mirrors.agent-coordinator"
_RETIRED_KEY = "plugin.mirrors.coordinator-claude"
_FIELDS = ("propagation_mode", "live_path", "source_path")
_SECTION_HEADER = f"[{_KEY}]"


def _toml_escape(s: str) -> str:
    s = s.replace("\\", "\\\\")
    s = s.replace('"', '\\"')
    s = s.replace("\n", "\\n")
    s = s.replace("\t", "\\t")
    s = s.replace("\r", "\\r")
    return s


def _flat(text: str) -> dict:
    return _flatten(tomllib.loads(text)) if text.strip() else {}


def _folded(path: str) -> str:
    # trap: on Windows normcase turns every "/" into a backslash.
    return os.path.normcase(path).replace("\\", "/") + "/"


def _key_form(path: str, roots: dict) -> str:
    """`path` as `${repos.<slug>}/tail` when it lies under a registered repo: a full path there breaks when the repo
    moves, and `machine-local set` refuses it."""
    spelled = path.replace("\\", "/").rstrip("/")
    best: "tuple[str, str] | None" = None
    for key, root in roots.items():
        if not key.startswith("repos.") or not isinstance(root, str):
            continue
        base = root.strip().replace("\\", "/").rstrip("/")
        if len(base) <= 3 or base.startswith("${"):
            continue
        if _folded(spelled).startswith(_folded(base)):
            if best is None or len(base) > len(best[1]):
                best = (key, base)
    if best is None:
        return path
    return "${" + best[0] + "}" + spelled[len(best[1]):]


def _usable(value: object, roots: dict) -> bool:
    text = expand_keyref(str(value or "").strip(), roots.get)
    return bool(text) and not is_retired_market_path(text) and Path(text).is_dir()


def _missing_fields(text: str, live_path: str, tracked: dict) -> dict:
    """The fields to add under the current key: the retired key's own values where they still name a folder."""
    flat = {**tracked, **{k: v for k, v in _flat(text).items() if v not in ("", None)}}
    wanted = {"propagation_mode": str(flat.get(f"{_RETIRED_KEY}.propagation_mode") or "source_is_live")}
    old_live = flat.get(f"{_RETIRED_KEY}.live_path")
    wanted["live_path"] = str(old_live) if _usable(old_live, flat) else live_path
    old_source = flat.get(f"{_RETIRED_KEY}.source_path")
    if _usable(old_source, flat):
        wanted["source_path"] = str(old_source)
    out = {}
    for field in _FIELDS:
        if field in wanted and not flat.get(f"{_KEY}.{field}"):
            value = wanted[field]
            out[field] = value if field == "propagation_mode" else _key_form(value, flat)
    return out


def _with_fields(text: str, fields: dict) -> str:
    lines = [f'{field} = "{_toml_escape(value)}"' for field, value in fields.items()]
    if not lines:
        return text
    present = [line.strip() for line in text.splitlines()]
    if _SECTION_HEADER in present:
        out = text.splitlines()
        at = present.index(_SECTION_HEADER) + 1
        blank = {f"{field} = {quote}{quote}" for field in fields for quote in ("'", '"')}
        end = next((i for i in range(at, len(out)) if present[i].startswith("[")), len(out))
        kept = [line for line in out[at:end] if line.split("#")[0].strip() not in blank]
        return "\n".join(out[:at] + lines + kept + out[end:]) + "\n"
    base = text or "schema = 1\n"
    return base.rstrip("\n") + "\n\n" + "\n".join(
        [
            _SECTION_HEADER,
            "# Live install IS canonical source — registered automatically by /coordinator:install",
            "# Drift probe and refresh script treat this as n/a-by-design; no git/venv legs to check.",
            *lines,
        ]
    ) + "\n"


def resolve_registry_path() -> Path:
    return machine_local_dir() / "registry.local.toml"


def register(reg_path: Path, live_path: str, check_only: bool) -> int:
    existing = reg_path.read_text(encoding="utf-8") if reg_path.exists() else ""
    try:
        registered = bool(_flat(existing).get(f"{_KEY}.live_path"))
    except tomllib.TOMLDecodeError as exc:
        print(f"{_PROG}: {reg_path} is not readable TOML: {exc}", file=sys.stderr)
        return 1

    if check_only:
        if registered:
            print("coordinator_plugin_mirrors: ready")
            return 0
        print(f"coordinator_plugin_mirrors: check failed: {_KEY}.live_path absent from {reg_path} (would write)")
        return 1

    tracked = load_flat_registry_file(reg_path.parent / "registry.toml")
    if not _missing_fields(existing, live_path, tracked):
        print(f"{_KEY} already registered — skipping.")
        return 0

    from coordinator_core.install._shared import ml_replace_registry

    def _add_missing(old_text: str) -> str:
        return _with_fields(old_text, _missing_fields(old_text, live_path, tracked))

    ok, reason = ml_replace_registry(
        _add_missing,
        registry_dir=str(reg_path.parent),
        plugin_root=str(Path(__file__).resolve().parents[2] / "coordinator"),
    )
    if not ok:
        print(f"{_PROG}: registering the coordinator mirror failed: {reason}", file=sys.stderr)
        return 1
    print(
        "Coordinator plugin registered (source_is_live mode). "
        "Drift probe will skip it as n/a-by-design."
    )
    return 0


def main(argv: List[str]) -> int:
    check_only = False
    live_path: Optional[str] = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--check-only":
            check_only = True
        elif arg == "--live-path":
            i += 1
            if i >= len(argv):
                print(f"{_PROG}: --live-path requires a value", file=sys.stderr)
                return 1
            live_path = argv[i]
        elif arg.startswith("--live-path="):
            live_path = arg.split("=", 1)[1]
        i += 1

    if live_path is None:
        print(f"{_PROG}: --live-path is required", file=sys.stderr)
        return 1

    reg_path = resolve_registry_path()
    return register(reg_path, live_path, check_only)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
