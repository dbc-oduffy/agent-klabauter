"""
coordinator_core.ops.doctor — the WS-9 out-of-harness health/repair command.

This is the on-demand install-works verdict: does THIS machine's install deliver working hooks
now. `validate-install-contract` answers a different question, whether the manifest is
packageable, a property of the source tree; one green is not the other.

WHY THIS EXISTS
    Five occurrences of the same incident class in two days (2026-07-28/29): a
    hook registration or a synced config file goes bad, and the tools needed to
    repair it (Write, Edit, Bash) are exactly the tools the break disables. A
    guard that runs through the tool it guards can detect a break but never
    repair it — see `docs/plans/2026-07-29-windows-viability-stop-the-spawn-
    storms.md` row WS-9 and coordinator-content-repo `state/2026-07-29-deleted-hook-scripts-
    bricked-every-write.md`. This module's PRIMARY invocation is a plain
    terminal (`python3 <this-repo>/coordinator/bin/doctor.py`, or the paired
    `doctor.cmd` on Windows) with NO Claude Code process involved, so a session
    with every tool call dead can still be diagnosed and partially repaired.

AUDIENCE
    A nervous operator, often on a machine they have force-shut-down before.
    Output is quiet on a clean layer (`## Layers` below never print a line for
    a layer with nothing to report) and loud, with a plain remediation, on a
    broken one. This is not a wall of diagnostics — see `render_report()`.

LAYERS CHECKED (each is one `Layer` in `run_doctor()`'s return list; the last, install drift, imports
    the content root's coordinator_install.py and reports manifest/step disagreement without a spawn)
    1. Sibling resolution     — can this machine resolve agent-klabauter's own
       root and coordinator-content-repo's root via the settings-home ladder? (the same
       resolution every coordinator bin/ trampoline depends on.)
    2. Hook registration      — every `coordinator/hooks/hooks.json` command
       (coordinator-content-repo side) resolves to a script that exists on disk, and reports
       whether it routes through the fail-open launcher
       (`coordinator/hooks/fail_open_launcher.py`, DoE 7e5b546a9) or is a bare
       command that would brick every tool call if its target ever goes
       missing. Also inspects a `hooks` block inside `~/.claude/settings.json`
       itself, if one is present — WS-12 has not yet decided whether the
       settings.json-generated copy survives, so this checks both surfaces
       rather than assuming one.
    3. Foreign-platform paths — `~/.claude/settings.json` /
       `settings.local.json` for a path or env-var-reference shaped for the
       OTHER platform (the 2026-07-28 four-brick incident). Delegates to the
       already-built, already-tested
       `coordinator_core.ops.session.guard_foreign_platform_paths` module —
       this file does not re-derive that detector.
    4. Hooks kill-switch      — reports whether
       `~/.claude/.coordinator-hooks-disabled` is armed. Detect-only: WS-12 is
       an open design fork over what this marker should mean going forward
       ("DO NOT RESOLVE THE FORK BY ASSUMPTION") and the marker's own file is
       gitignored per-machine state, not this doctor's to toggle on a guess.
    5. Resolve-agent-klabauter shim freshness — does the INSTALLED
       `_resolve_agent_klabauter.py` (settings-home `bin/`, and the `~/.claude/bin`
       compat mirror if present) content-match the source copy at
       `<agent-klabauter-live-root>/coordinator/lib/resolve-agent-klabauter/_resolve_agent_klabauter.py`?
       Detect-only (P105-C5): a content-stale shim is reported, never
       silently overwritten — see `_check_shim_freshness`'s own docstring.
    7. Hook-command interpreter resolvability — for each DISTINCT interpreter
       named across every registered hook command (hooks.json + the
       settings.json hooks block), does it resolve via `shutil.which` against
       this process's PATH? An unresolvable interpreter means every hook
       command using it fails open, so the guards it was meant to run
       silently never run. Detect-only, no spawn — see
       `_check_hook_interpreter_resolvability`'s own docstring.
    8. Install manifest and steps agree — (the install-drift layer above).
    9. Hook delivery is not duplicated — the SessionStart reader
       `detect_hook_delivery_duplication`: broken on double-fire, unknown when
       the content root or manifest cannot be read. Composed from
       `doctor_boot_banners`.
    10. Hook plane is armed   — the SessionStart reader `derive_hook_plane`:
       will a session launched here run hooks, and does the content-root pointer resolve
       through a rung the no-launcher fences read? Composed from
       `doctor_boot_banners`.
    The kill-switch layer (4) renders the marker through
    `evaluate_hooks_kill_switch_full_detail`, the same text the boot banner's
    on-demand door prints.

REPAIR POSTURE — what this command fixes vs. only reports, and why
    Exactly one layer is auto-repairable, and only when `--fix` is passed
    (never on a bare read): layer 2's BARE (non-fail-open-wrapped) hook
    command entries in coordinator-content-repo's `coordinator/hooks/hooks.json`. This is
    safe because (a) `hooks.json` is not the bidirectionally-synced file —
    `~/.claude/settings.json` is, and this doctor never writes that one — and
    (b) the wrap is idempotent and already covered by the fail_open_launcher
    module's own tests; `--fix` only ever adds the wrapper, never removes or
    reorders anything. Every other layer is DETECT-ONLY BY CONSTRUCTION:
      - foreign-platform paths and the settings.json hooks block live in a
        file synced across machines via git; a same-host "repair" can
        localize the file to this machine's own form and clobber the other
        machine's next pull. Hand-fix only.
      - the kill-switch marker's correct state is an open design decision
        (WS-12), not a fact this command can derive.
    Absence of a check must not read as the check passing: a layer that could
    not be evaluated (unresolvable sibling root, unreadable hooks.json, etc.)
    reports itself as UNKNOWN, distinct from OK.

Spec backlink: coordinator-content-repo:pln-windows-viability-stop-the-spa-b969d9 WS-9 / AC-28
"""

from __future__ import annotations

import re
import json
import os
import shlex
import shutil
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional

from coordinator_core.data_root import content_root_for, content_root_or_private
from coordinator_core.rag_servers import SERVERS
from coordinator_core.session.declared_writes import declare_write

_HOOK_SEAM_MARKER = "COORDINATOR HOOK SEAM"
_PLUGIN_ROOT_TOKEN = "${CLAUDE_PLUGIN_ROOT}"
_HOOKS_DISABLED_MARKER_NAME = ".coordinator-hooks-disabled"

# Non-"command" `type` values this layer knows have no script path to audit.
# Anything else present-and-non-"command" (a typo like "Command"/"cmd") is an
# unrecognized shape, not a legitimate skip — see _check_one_hooks_doc.
_KNOWN_NON_COMMAND_HOOK_TYPES = {"http"}

# Generator-provenance: the only auto-repair write (--fix, layer 2) targets
# coordinator-content-repo's coordinator/hooks/hooks.json -- a sibling repo's tree, never
# agent-klabauter's own.
GENERATES = []


# ---------------------------------------------------------------------------
# Result shape
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    """One concrete, actionable line item within a layer."""

    severity: str  # "broken" | "info" | "repaired"
    message: str


@dataclass
class Layer:
    name: str
    status: str  # "ok" | "broken" | "unknown"
    findings: List[Finding] = field(default_factory=list)


@dataclass
class DoctorReport:
    layers: List[Layer] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return all(layer.status == "ok" for layer in self.layers)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _config_dir() -> Path:
    """Mirrors `guard_settings_json_write._config_dir()` — the live
    `~/.claude`-analog directory, CLAUDE_CONFIG_DIR-overridable."""
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    if raw:
        return Path(raw)
    from coordinator_core._settings_home import home_dir

    return home_dir() / ".claude"


_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LAUNCHER_BASENAME = "hook-run"


def _is_launcher_argv(argv: List[str]) -> bool:
    """True for a `hook-run <module> ...` registration: the settings-home
    launcher runs an engine hook module, so there is no script path to audit."""
    base = os.path.basename(argv[0].replace("\\", "/")).lower()
    if base.endswith(".exe"):
        base = base[: -len(".exe")]
    return base == _LAUNCHER_BASENAME


def _hook_argv(hook: dict) -> Optional[List[str]]:
    """Return a hook registration's full argv, across both encodings the fleet
    ships.

    Legacy string form puts the whole invocation in `command`
    (`python3 -c '<bootstrap>' <script> [args...]`, or bare
    `python3 <script> [args...]`). Exec form — what `fail_open_launcher
    .wrap_command_exec` emits and what every registration in coordinator-content-repo's
    hooks.json now uses — puts the bare interpreter in `command` and the real
    argv in `args`, so no shell is ever in the path.

    NEGATIVE SPEC: never `shlex.split` an exec-form `args` entry. Its elements
    are passed to the child verbatim; splitting the `-c` payload on whitespace
    would fabricate tokens that no process ever sees.

    NEGATIVE SPEC: never POSIX-split the legacy form on Windows. POSIX mode
    treats a backslash as an escape, so a native path of the form
    `<drive>:\\hooks\\scripts\\dispatch.py` splits to `<drive>:hooksscripts
    dispatch.py` — a path that stats absent, making the layer report a false
    "registered script missing on disk" for a registration that is in fact
    fine. `posix=False` keeps the separators and, because it also keeps
    surrounding quotes on quoted tokens, those are stripped back off here.
    """
    command = hook.get("command")
    if not isinstance(command, str) or not command:
        return None
    args = hook.get("args")
    if isinstance(args, list) and args:
        return [command] + [a for a in args if isinstance(a, str)]
    posix = os.name != "nt"
    try:
        tokens = shlex.split(command, posix=posix)
    except ValueError:
        return None
    if not posix:
        tokens = [_strip_enclosing_quotes(t) for t in tokens]
    while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
        tokens = tokens[1:]
    return tokens or None


def _strip_enclosing_quotes(token: str) -> str:
    """Drop one matched pair of surrounding quotes from a non-POSIX shlex token.

    `shlex.split(posix=False)` is the only split that survives Windows path
    separators, but it hands back quoted tokens with their quotes still
    attached — so a quoted path containing a space would otherwise stat as a
    path whose first character is a quote."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _extract_script_path(argv: List[str]) -> Optional[str]:
    """Return the underlying script path a hook's argv invokes — the target
    script, not the bootstrap trampoline or the injector appended after it.

    Both encodings reduce to the same argv shape once `_hook_argv` has
    normalised them, so one rule covers both: skip the interpreter and any
    `-c` payload, then take the first `.py`-suffixed entry. In exec form that
    is `args[2]`, ahead of the injector and bootstrap paths the loader pops off
    the tail; in the legacy wrapped form it is the token after the quoted
    bootstrap; bare, it is the token right after the interpreter.

    The interpreter is matched on its BASENAME, case-folded and stripped of an
    `.exe` suffix, never on the whole token. Windows is first-class and an
    ABSOLUTE interpreter path is its ordinary registration shape; a bare
    `python3` found on `$PATH` is the POSIX case, not the general one. Matching
    the full token reported "command shape not understood" for
    `C:\\...\\Python313\\python3.EXE <script>.py` — a live hook firing on every
    tool call — and a checker that calls a working registration broken is worse
    than one that stays quiet: it is the finding a reader learns to scroll past
    before a true one arrives.
    """
    if not argv:
        return None
    interpreter = os.path.basename(argv[0].replace("\\", "/")).lower()
    if interpreter.endswith(".exe"):
        interpreter = interpreter[: -len(".exe")]
    if interpreter not in ("python3", "python"):
        return None
    rest = argv[1:]
    if rest and rest[0] == "-c":
        rest = rest[2:]
    if (
        rest
        and os.path.basename(rest[0].replace("\\", "/")) == "unimatrix-hook-run.py"
        and "--" in rest
    ):
        rest = rest[rest.index("--") + 1:]
    for token in rest:
        if token.endswith(".py"):
            return token
    return None


def _resolve_plugin_root_token(path: str, resolved_root: Optional[str]) -> str:
    if _PLUGIN_ROOT_TOKEN not in path or not resolved_root:
        return path
    # On a published flat mirror the plugin root IS the resolved root; expanding to
    # `<resolved_root>/coordinator` there made every registered script read as
    # missing on disk. content_root_or_private falls back to that same join
    # so a root that holds neither layout still reports the same path it
    # always did (overengineering-reviewer finding 2).
    return path.replace(_PLUGIN_ROOT_TOKEN, content_root_or_private(resolved_root))


def _iter_hook_commands(hooks_doc: Any):
    """Yield every (event, matcher_index, hook_index, argv, hook_type) tuple in
    a hooks.json-shaped or settings.json `hooks`-block-shaped document.

    `hook_type` is the entry's own `type` field, defaulted to `"command"` when
    absent (the historical shape). It rides along so the caller can tell "a
    command registration I could not read" from "not a command registration at
    all" — a distinction with teeth: the live PreToolUse fan-in is a
    `type: "http"` entry pointing at the warm engine, it has no script path by
    construction, and reporting it as an unreadable command called the warm
    entrypoint broken on a healthy box.

    `argv` is the normalised full invocation from `_hook_argv`, so callers see
    one shape whether the registration is legacy-string or exec-form. Yielding
    the raw `command` string instead is what made this layer vacuous against
    exec form: `command` is then just `python3`.

    NEGATIVE SPEC: a dict-shaped hook entry is always yielded, even when
    `_hook_argv` cannot parse it (`argv is None`). Skipping unparseable
    entries here — rather than handing the caller a `None` argv to turn into
    a Finding — is exactly the "OK on zero parsed registrations" pathology
    this module's status derivation exists to close, moved one call frame
    earlier: a doc where every hook's `command` is missing/non-string/empty
    would parse zero entries and report `ok` on a check it never performed.
    """
    hooks_block = hooks_doc.get("hooks") if isinstance(hooks_doc, dict) else None
    if not isinstance(hooks_block, dict):
        return
    for event, matcher_blocks in hooks_block.items():
        if not isinstance(matcher_blocks, list):
            continue
        for m_idx, block in enumerate(matcher_blocks):
            if not isinstance(block, dict):
                continue
            for h_idx, hook in enumerate(block.get("hooks", []) or []):
                if not isinstance(hook, dict):
                    continue
                hook_type = hook.get("type")
                if not isinstance(hook_type, str) or not hook_type:
                    hook_type = "command"
                yield event, m_idx, h_idx, _hook_argv(hook), hook_type


# ---------------------------------------------------------------------------
# Layer 1 — sibling resolution
# ---------------------------------------------------------------------------


def _check_sibling_resolution() -> Layer:
    findings: List[Finding] = []
    status = "ok"

    from coordinator_core.engine_root import coordinator_engine_root

    try:
        agent_klabauter_root = coordinator_engine_root()
    except RuntimeError as exc:
        status = "broken"
        # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 1)
        from coordinator_core._settings_home import settings_home
        repair = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "machine-local.py"
        registry = Path(os.environ.get("MACHINE_LOCAL_REGISTRY_DIR") or settings_home() / "machine-local") / "registry.local.toml"
        findings.append(Finding("broken", f'engine root did not resolve: {exc}; repair: "{sys.executable}" "{repair}" set repos.agent_klabauter "<stamped-engine-checkout>" (registry: {registry})'))
        agent_klabauter_root = None
    else:
        if not os.path.isdir(os.path.join(agent_klabauter_root, "coordinator_core")):
            status = "broken"
            # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 2)
            findings.append(
                Finding(
                    "broken",
                    f"resolved engine root '{agent_klabauter_root}' has no "
                    "coordinator_core/ — wrong path or partial checkout.",
                )
            )

    from coordinator_core.content_root import read_content_root

    resolved_root = read_content_root()
    if not resolved_root:
        status = "broken"
        # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 3)
        findings.append(
            Finding(
                "broken",
                "content root did not resolve — set it via "
                "'machine-local set repos.content_root <path>', or repair the "
                "content-root pointer under the settings-home machine-local dir.",
            )
        )
    else:
        content_root = content_root_for(resolved_root)
        hooks_json = None if content_root is None else content_root / "hooks" / "hooks.json"
        if hooks_json is None or not hooks_json.is_file():
            status = "broken"
            detail = (
                "holds neither coordinator content layout (no coordinator/ directory, "
                "no .claude-plugin/plugin.json)"
                if hooks_json is None
                else f"has no hooks/hooks.json at {hooks_json}"
            )
            # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 3)
            findings.append(
                Finding(
                    "broken",
                    f"resolved content root '{resolved_root}' {detail} — "
                    "wrong path or partial checkout.",
                )
            )

    return Layer("Sibling repo resolution (engine + content root)", status, findings)


# ---------------------------------------------------------------------------
# Layer 2 — hook registration health
# ---------------------------------------------------------------------------


def _check_one_hooks_doc(
    doc_path: Path, resolved_root: Optional[str], label: str
) -> "tuple[str, List[Finding], bool]":
    """Returns (status, findings, present). `present` is False only for the
    "file does not exist at all" case — the expected, silent, clean state for
    `~/.claude/settings.json` right now (plugin-side delivery from hooks.json
    is live; see module docstring). A present-but-unreadable/unparsable file
    is a real finding, not silence."""
    if not doc_path.is_file():
        return "unknown", [], False

    try:
        with doc_path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        return "unknown", [Finding("broken", f"{label}: unreadable/unparsable: {exc}")], True

    findings: List[Finding] = []
    missing = 0
    bare = 0
    total = 0
    non_command = 0

    for event, m_idx, h_idx, argv, hook_type in _iter_hook_commands(doc):
        if hook_type != "command":
            if hook_type in _KNOWN_NON_COMMAND_HOOK_TYPES:
                # Not a command registration, so it has no script path to audit
                # and nothing this layer can say about it. Counted, never
                # asserted on: the live PreToolUse fan-in is `type: "http"`
                # into the warm engine, and calling that "command shape not
                # understood" reported the healthy warm entrypoint as broken.
                non_command += 1
                continue
            # A present type that is neither "command" nor a known
            # non-command shape (e.g. a hand-edit typo like "Command" or
            # "cmd") is not "nothing to audit" — it's a registration this
            # layer cannot read. Review: coordinator:code-reviewer Finding 3
            # — silently folding it into non_command made a mistyped type
            # indistinguishable from a legitimate http entry. `broken` (not
            # `info`) because an unreadable registration is closer to "this
            # entry cannot be verified at all" than to "nothing to see" —
            # the same posture the module already takes for unparsable argv
            # shapes just below.
            findings.append(
                Finding(
                    "broken",
                    f"{label} [{event}/{m_idx}/{h_idx}]: unrecognized hook "
                    f"type {hook_type!r} — not 'command' and not a known "
                    f"non-command type ({sorted(_KNOWN_NON_COMMAND_HOOK_TYPES)!r}).",
                )
            )
            continue
        total += 1
        if argv is None:
            findings.append(
                Finding("broken", f"{label} [{event}/{m_idx}/{h_idx}]: command shape not understood.")
            )
            continue
        if _is_launcher_argv(argv):
            continue
        wrapped = any(_HOOK_SEAM_MARKER in token for token in argv)
        script = _extract_script_path(argv)
        if script is None:
            findings.append(
                Finding("broken", f"{label} [{event}/{m_idx}/{h_idx}]: command shape not understood.")
            )
            continue
        resolved = _resolve_plugin_root_token(script, resolved_root)
        if not os.path.isfile(resolved):
            missing += 1
            findings.append(
                Finding(
                    "broken",
                    f"{label} [{event}/{m_idx}/{h_idx}]: registered script missing on disk: "
                    f"{resolved}"
                    + ("" if wrapped else " (NOT fail-open-wrapped — this would brick every tool call)"),
                )
            )
        if not wrapped:
            bare += 1

    if total == 0:
        # An unrecognized-type finding may already be sitting in `findings`
        # even though no command was ever counted — that's a real `broken`,
        # not the quiet "nothing to audit" case below, so it takes priority.
        if any(f.severity == "broken" for f in findings):
            return "broken", findings, True
        if non_command:
            # Says WHY it is quiet. "ok with nothing audited" and "ok, all
            # registrations pass" are the same word, and this module's whole
            # posture is that absence of a check must never be indistinguishable
            # from the check passing.
            return "ok", findings + [
                Finding(
                    "info",
                    f"{label}: no command registrations to audit "
                    f"({non_command} non-command hook(s), e.g. type: http).",
                )
            ], True
        return "ok", findings, True

    if bare:
        findings.append(
            Finding(
                "info",
                f"{label}: {bare}/{total} hook command(s) are bare (not routed through "
                "fail_open_launcher) — run with --fix to wrap them.",
            )
        )

    # NEGATIVE SPEC: never derive this from the `missing` counter. `missing`
    # only counts registrations that parsed and then failed the stat, so a doc
    # where nothing parses at all — every entry a `broken` finding — reported
    # `ok`, and the layer went green on a check it had not performed. Status
    # follows the findings the layer itself emitted, so any future encoding
    # change fails loud instead of vacuously passing.
    status = "broken" if any(f.severity == "broken" for f in findings) else "ok"
    return status, findings, True


def _check_hook_registration() -> Layer:
    from coordinator_core.content_root import read_content_root

    resolved_root = read_content_root()
    findings: List[Finding] = []
    statuses: List[str] = []

    content_root = content_root_for(resolved_root)
    if content_root is not None:
        hooks_json = content_root / "hooks" / "hooks.json"
        status, doc_findings, present = _check_one_hooks_doc(hooks_json, resolved_root, "hooks.json")
        if present:
            statuses.append(status)
        findings.extend(doc_findings)
    else:
        statuses.append("unknown")
        # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 1/whole-file basis)
        findings.append(
            Finding("broken", "hooks.json: cannot check — content root unresolved.")
        )

    settings_path = _config_dir() / "settings.json"
    status, doc_findings, present = _check_one_hooks_doc(
        settings_path, resolved_root, "settings.json hooks block"
    )
    # A present-and-empty (no hooks key at all) or genuinely-absent
    # settings.json is the expected clean state right now (plugin-side
    # delivery from hooks.json is live) — deliberately silent, not folded
    # into the overall status. Only a present-but-broken settings.json
    # (unreadable, or entries that resolve to a missing script) surfaces.
    if doc_findings:
        statuses.append(status)
        findings.extend(doc_findings)

    if "broken" in statuses:
        overall = "broken"
    elif all(s == "unknown" for s in statuses):
        overall = "unknown"
    else:
        overall = "ok"

    return Layer("Hook registration (hooks.json + settings.json)", overall, findings)


#: Process-scope lock + refcount table guarding the `sys.path` push/pop
#: below (C10, staff-eng review finding 8). The naive shape — a per-call
#: `inserted = dir not in sys.path` check, insert, then unconditional
#: `sys.path.remove(dir)` in a `finally` — is a first-match-by-VALUE
#: removal: under two interleaved warm dispatches both needing the SAME
#: `hooks_lib_dir` (the common case — most sessions target one coordinator-content-repo
#: root), the FIRST caller to finish can pop the entry while the SECOND
#: caller's still-in-flight `import fail_open_launcher` is relying on it
#: being present, stripping a peer's still-needed path entry mid-import.
#: Refcounting fixes this: the directory is only ever actually removed from
#: `sys.path` once every concurrent holder has released it.
_SYS_PATH_LOCK = threading.Lock()
_SYS_PATH_REFCOUNTS: dict = {}


# tracks, per
# dir_path, whether THIS module's own `_sys_path_push` was the call that
# actually inserted the entry, separately from the borrow count. Without
# this, a `dir_path` already present in `sys.path` for a reason outside this
# refcounting (PYTHONPATH, another module, a future second call site) would
# be treated as "count==0 -> we must insert" on first touch, inserting a
# duplicate, and the matching pop would then genuinely `sys.path.remove` an
# entry this module never owned once the count reached 0 — the exact
# "strip a peer's still-needed path entry" bug class C10 exists to close,
# just relocated from a race to a pre-populated path.
_SYS_PATH_OWNED: set = set()


def _sys_path_push(dir_path: str) -> None:
    """Add *dir_path* to `sys.path` (front) if not already held, and record
    one more holder. Pair with `_sys_path_pop` in a `try`/`finally`."""
    with _SYS_PATH_LOCK:
        count = _SYS_PATH_REFCOUNTS.get(dir_path, 0)
        if count == 0 and dir_path not in sys.path:
            sys.path.insert(0, dir_path)
            _SYS_PATH_OWNED.add(dir_path)
        _SYS_PATH_REFCOUNTS[dir_path] = count + 1


def _sys_path_pop(dir_path: str) -> None:
    """Release one holder of *dir_path*; only actually removed from
    `sys.path` once the last concurrent holder releases it, and only if this
    module's own `_sys_path_push` was the one that inserted it."""
    with _SYS_PATH_LOCK:
        count = _SYS_PATH_REFCOUNTS.get(dir_path, 0)
        if count <= 1:
            _SYS_PATH_REFCOUNTS.pop(dir_path, None)
            if dir_path in _SYS_PATH_OWNED:
                _SYS_PATH_OWNED.discard(dir_path)
                try:
                    sys.path.remove(dir_path)
                except ValueError:
                    pass  # already absent — nothing to release
        else:
            _SYS_PATH_REFCOUNTS[dir_path] = count - 1


def _fix_bare_hook_commands(fix_report: List[str]) -> None:
    """--fix action: wrap every bare (unwrapped) command in coordinator-content-repo's
    hooks.json via the real, already-tested fail_open_launcher.wrap_command —
    imported from its actual source location rather than re-derived here, so
    this command shares the exact same wrapping logic the rest of the fleet
    already relies on. Idempotent: is_wrapped() entries are left untouched.
    Does NOT touch ~/.claude/settings.json — that file is bidirectionally
    synced and out of scope for auto-repair (see module docstring)."""
    from coordinator_core.content_root import read_content_root

    content_root = content_root_for(read_content_root())
    if content_root is None:
        # foreign-identity: NOT-REACHABLE — doctor op, never invoked by a example-retrieval-repo EM (audit row 1/whole-file basis)
        fix_report.append("--fix: skipped hooks.json wrap — content root unresolved.")
        return

    hooks_json_path = content_root / "hooks" / "hooks.json"
    if not hooks_json_path.is_file():
        fix_report.append(f"--fix: skipped hooks.json wrap — not found at {hooks_json_path}.")
        return

    hooks_lib_dir = str(content_root / "hooks")
    _sys_path_push(hooks_lib_dir)
    try:
        import fail_open_launcher
    except ImportError as exc:
        fix_report.append(f"--fix: skipped hooks.json wrap — fail_open_launcher unimportable: {exc}")
        return
    finally:
        _sys_path_pop(hooks_lib_dir)

    try:
        with hooks_json_path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        fix_report.append(f"--fix: skipped hooks.json wrap — unreadable: {exc}")
        return

    wrapped_count = 0
    hooks_block = doc.get("hooks") if isinstance(doc, dict) else None
    if isinstance(hooks_block, dict):
        for matcher_blocks in hooks_block.values():
            if not isinstance(matcher_blocks, list):
                continue
            for block in matcher_blocks:
                if not isinstance(block, dict):
                    continue
                for hook in block.get("hooks", []) or []:
                    if not isinstance(hook, dict):
                        continue
                    command = hook.get("command")
                    if not isinstance(command, str) or not command:
                        continue
                    # `is_wrapped` is dict-aware: hand it the whole hook when
                    # the registration is exec-form (marker lives in args[1]),
                    # the command string when it is the legacy single-string
                    # form (marker is a substring of the command).
                    probe = hook if isinstance(hook.get("args"), list) else command
                    if fail_open_launcher.is_wrapped(probe):
                        continue
                    try:
                        wrapped = fail_open_launcher.wrap_command_exec(command)
                    except (ValueError, AttributeError):
                        # command shape this hook cannot wrap; leave it unwrapped
                        continue
                    hook["command"] = wrapped["command"]
                    hook["args"] = wrapped["args"]
                    wrapped_count += 1

    if wrapped_count == 0:
        fix_report.append("--fix: hooks.json — nothing to wrap (all entries already fail-open).")
        return

    with hooks_json_path.open("w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    # DR-276: declared AFTER the write lands, never before — the contract is a
    # report of what was ACTUALLY written, not of an intended surface.
    declare_write(hooks_json_path)
    fix_report.append(
        f"--fix: wrapped {wrapped_count} bare hook command(s) in {hooks_json_path} "
        "(left in the working tree — this command never commits)."
    )


# ---------------------------------------------------------------------------
# Layer 3 — foreign-platform paths
# ---------------------------------------------------------------------------


def _check_foreign_platform_paths() -> Layer:
    from coordinator_core.ops.session.guard_foreign_platform_paths import (
        evaluate_foreign_platform_paths,
    )

    config_dir = _config_dir()
    findings: List[Finding] = []
    for name in ("settings.json", "settings.local.json"):
        path = config_dir / name
        try:
            banner = evaluate_foreign_platform_paths(path, config_dir=config_dir)
        except Exception as exc:  # defensive: this layer must never crash the run
            findings.append(Finding("broken", f"{name}: foreign-path check raised {exc!r}."))
            continue
        if banner:
            findings.append(Finding("broken", f"{name}: foreign-platform path(s) detected.\n{banner}"))

    status = "broken" if findings else "ok"
    return Layer("Foreign-platform paths in settings.json", status, findings)


# ---------------------------------------------------------------------------
# Layer 4 — hooks kill-switch marker
# ---------------------------------------------------------------------------


def _check_kill_switch_marker() -> Layer:
    marker = _config_dir() / _HOOKS_DISABLED_MARKER_NAME
    if not marker.is_file():
        return Layer("Hooks generation kill-switch", "ok", [])
    from coordinator_core.ops.session.guard_settings_integrity import (
        evaluate_hooks_kill_switch_full_detail,
    )

    findings = [Finding("info", evaluate_hooks_kill_switch_full_detail(_config_dir()))]
    return Layer("Hooks generation kill-switch", "ok", findings)


# ---------------------------------------------------------------------------
# Git-hook generation currency
# ---------------------------------------------------------------------------

_GIT_HOOK_GEN_RE = re.compile(r"coordinator-hook-gen: (\d+)")

#: Hook name -> `git_hook_install` entrypoint that regenerates it. The single
#: source for both the staleness verdict and the repair: a hook with no
#: installer (post-commit is an inert no-op) is never judged, so BROKEN always
#: means `--fix` can clear it.
_GEN_INSTALLERS = {"prepare-commit-msg": "ensure_prepare_commit_msg_hook"}


def _git_hook_install():
    """Import the emitter, which lives in `coordinator/bin/lib`, not on sys.path.

    Returns None when it cannot be found — a doctor check must degrade to
    `unknown` rather than raise, since it runs on machines whose layout is the
    thing being diagnosed.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "coordinator" / "bin" / "lib"
        if (cand / "git_hook_install.py").is_file():
            _sys_path_push(str(cand))
            try:
                import git_hook_install  # noqa: PLC0415

                return git_hook_install
            except Exception:
                return None
            finally:
                _sys_path_pop(str(cand))
    return None


def _stale_generation_hooks(ghi) -> tuple[List[tuple], Optional[int]]:
    """Every registered clone whose installed hook predates the emitter's stamp.

    Reads only — the repair is `_fix_stale_hook_generations`. Returns
    (rows, current_stamp), each row (repo_name, repo_path, hook_name, found_gen).
    """
    try:
        from coordinator_core.machine_resolver import merged_flat_registry
    except Exception:
        return [], None
    current = getattr(ghi, "_HOOK_GEN_STAMP", None)
    if current is None:
        return [], None

    stale: List[tuple] = []
    for key, path in sorted(merged_flat_registry().items()):
        if not key.startswith("repos.") or not path:
            continue
        name = key.split(".", 1)[1]
        for hook in _GEN_INSTALLERS:
            f = Path(path) / ".git" / "hooks" / hook
            if not f.is_file():
                continue  # absent is not stale — never install where nothing was
            try:
                body = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = _GIT_HOOK_GEN_RE.search(body)
            if not m:
                continue  # unstamped: a foreign or hand-written hook, not ours to touch
            if int(m.group(1)) != current:
                stale.append((name, path, hook, int(m.group(1))))
    return stale, current


def _check_hook_generation_currency() -> Layer:
    """Do the INSTALLED hook bodies match the generator?

    Exists because `_HOOK_GEN_STAMP` made currency decidable and nothing
    consumed it. Measured 2026-08-25: 15 of 16 registered clones sat at gen 4
    against an emitter at 8, so every guard emitted into those bodies was live
    in the generator and dead on every box. The only non-test caller of the
    installer entrypoints ran at registration time, so a stamp bump reached
    only repos someone happened to re-register.

    That gap is why this check reports the INSTALLED artifact rather than the
    generator: a session that reads the emitter concludes the guard is present
    and is right about the generator and wrong about the machine. Two sessions
    reached wrong conclusions from exactly that on 2026-08-25.

    NEGATIVE SPEC: an absent hook is not stale, and an unstamped hook is not
    ours -- neither is repaired. Installing where nothing was installed, or
    rewriting a body carrying no `coordinator-hook-gen` line, would make this
    check a fleet-wide hook installer wearing a diagnostic's costume.
    """
    name = "Git-hook generation currency"
    ghi = _git_hook_install()
    if ghi is None:
        return Layer(name, "unknown", [Finding("info", "git_hook_install not importable — cannot compare generations")])

    stale, current = _stale_generation_hooks(ghi)
    if current is None:
        return Layer(name, "unknown", [Finding("info", "no machine registry or no _HOOK_GEN_STAMP — nothing to compare")])
    if not stale:
        return Layer(name, "ok", [])

    repos = sorted({row[0] for row in stale})
    findings = [
        Finding(
            "broken",
            f"{len(stale)} installed hook(s) across {len(repos)} repo(s) predate the emitter "
            f"(gen {current}) — the guards in those bodies are not live on this machine. "
            "Re-run with --fix. Repos: " + ", ".join(repos),
        )
    ]
    return Layer(name, "broken", findings)


def _fix_stale_hook_generations(fix_report: List[str]) -> None:
    """Regenerate every stale installed hook to the emitter's current stamp.

    Idempotent by construction: the installer entrypoints return
    `already-current` when a body is at the stamp, so re-running is free. Only
    `.git/hooks/` is written, which is untracked and per-clone -- nothing
    tracked is mutated in any sibling repo.
    """
    ghi = _git_hook_install()
    if ghi is None:
        return
    stale, current = _stale_generation_hooks(ghi)
    if not stale or current is None:
        return

    bin_dir = None
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "coordinator" / "bin" / "lib" / "git_hook_install.py").is_file():
            bin_dir = str(parent / "coordinator" / "bin")
            break
    if bin_dir is None:
        return

    entry = {hook: getattr(ghi, attr, None) for hook, attr in _GEN_INSTALLERS.items()}
    # Hold the emitter's own directory on sys.path for the WHOLE sweep. The
    # installer lazy-imports siblings out of `coordinator/bin/lib` while it
    # runs, and `_git_hook_install` pops the path before returning -- so
    # repairing with the path already popped makes those imports fail inside a
    # function contractually forbidden from raising, which turns a failed
    # rewrite into a silent no-op that reports success.
    lib_dir = str(Path(bin_dir) / "lib")
    _sys_path_push(lib_dir)
    try:
        _repair_each(entry, stale, bin_dir, fix_report, current)
    finally:
        _sys_path_pop(lib_dir)


def _repair_each(entry, stale, bin_dir: str, fix_report: List[str], current: int) -> None:
    """One installer call per stale hook, each isolated from the others."""
    for repo_name, repo_path, hook, found in stale:
        fn = entry.get(hook)
        if fn is None:
            continue
        outcome: List[str] = []
        try:
            fn(bin_dir, root=repo_path, outcome=outcome)
        except Exception as exc:  # never let one clone stop the sweep
            fix_report.append(f"{repo_name}/{hook}: FAILED ({type(exc).__name__}: {exc})")
            continue
        f = Path(repo_path) / ".git" / "hooks" / hook
        m = _GIT_HOOK_GEN_RE.search(f.read_text(encoding="utf-8", errors="replace")) if f.is_file() else None
        now = int(m.group(1)) if m else None
        if now == current:
            fix_report.append(f"{repo_name}/{hook}: gen {found} -> {current} ({','.join(outcome) or 'rewritten'})")
        else:
            fix_report.append(f"{repo_name}/{hook}: STILL gen {now} after repair — investigate")


# ---------------------------------------------------------------------------
# Orchestration + rendering
# ---------------------------------------------------------------------------


def _blob_sha(path: Path) -> str:
    """Git blob SHA-1 of a file's raw bytes, computed in-process (no spawn)."""
    import hashlib

    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _check_shim_freshness() -> Layer:
    """Layer 6 — is the INSTALLED resolve-agent-klabauter shim content-current with
    the source copy it was installed from? (P105-C5)

    Compares `<settings-home>/bin/_resolve_agent_klabauter.py` (and the `~/.claude/bin`
    compat mirror, if present) against `<agent-klabauter-live-root>/coordinator/lib/
    resolve-agent-klabauter/_resolve_agent_klabauter.py`, comparing git blob SHAs computed in-process
    (`_blob_sha`); no process is spawned.

    Absence of a check is not a pass (this module's own stated rule): no
    shim installed on this box, or no resolvable source, is UNKNOWN with a
    Finding naming which; content differs is BROKEN with a remediation
    naming the runnable setup script; identical is OK and silent.

    DETECT-ONLY: this layer is never wired into `--fix` (`run_doctor`'s
    `fix` branch below does not call it). A shim rewrite would overwrite an
    installed file in the settings-home shim directory with source bytes
    sight-unseen — a blast radius the installer, not the doctor, owns. The
    doctor's job is to say the box is wrong, not to silently rewrite it.
    """
    name = "Resolve-agent-klabauter shim freshness"

    from coordinator_core.engine_root import coordinator_engine_root

    try:
        agent_klabauter_root = coordinator_engine_root()
    except RuntimeError as exc:
        return Layer(
            name,
            "unknown",
            [Finding("info", f"source engine root did not resolve — nothing to compare: {exc}")],
        )

    source_path = Path(agent_klabauter_root) / "coordinator" / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py"
    if not source_path.is_file():
        return Layer(
            name,
            "unknown",
            [Finding("info", f"source copy not found at '{source_path}' — nothing to compare")],
        )

    from coordinator_core._settings_home import settings_home

    candidates = [settings_home() / "bin" / "_resolve_agent_klabauter.py"]
    compat_mirror = Path(os.path.expanduser("~")) / ".claude" / "bin" / "_resolve_agent_klabauter.py"
    if compat_mirror not in candidates:
        candidates.append(compat_mirror)

    installed = [p for p in candidates if p.is_file()]
    if not installed:
        return Layer(
            name,
            "unknown",
            [Finding(
                "info",
                "no installed _resolve_agent_klabauter.py shim found under settings-home "
                "bin/ or the ~/.claude/bin compat mirror — nothing to compare",
            )],
        )

    try:
        out_lines = [_blob_sha(p) for p in [source_path, *installed]]
    except OSError as exc:
        return Layer(
            name,
            "unknown",
            [Finding("info", f"could not read source/installed shim copies for comparison ({exc})")],
        )

    source_sha = out_lines[0].strip()
    findings: List[Finding] = []
    status = "ok"
    for shim_path, sha_line in zip(installed, out_lines[1:]):
        if sha_line.strip() != source_sha:
            status = "broken"
            findings.append(
                Finding(
                    "broken",
                    f"installed shim '{shim_path}' content-differs from source "
                    f"'{source_path}' — run python3 {agent_klabauter_root}/scripts/setup.py to refresh it",
                )
            )
    return Layer(name, status, findings)


def _check_hook_interpreter_resolvability() -> Layer:
    """Layer 7 — item 7.1: does each DISTINCT hook-command interpreter
    resolve on this process's PATH?

    A registered script existing on disk (layer 2's check) says nothing
    about whether the interpreter that would run it is reachable at all —
    an interpreter absent from PATH fails the same way `fail_open_launcher`
    is built to tolerate: silently, with the guard simply never running.
    That is the consequence this layer's Finding names, not merely "this
    binary is missing".

    Reads the same two hooks docs `_check_hook_registration` reads
    (hooks.json under the resolved coordinator-content-repo content root, and any `hooks`
    block inside `~/.claude/settings.json`), collects each command
    registration's argv[0] basename — case-folded and `.exe`-stripped, the
    same normalization `_extract_script_path` already applies, so a native
    Windows absolute interpreter path is treated the same as a POSIX bareword
    — and resolves each DISTINCT one exactly once with `shutil.which`. No
    spawn: only `shutil.which` (a PATH stat) and a file read.

    Absence of a check is not a pass: no readable hooks doc at all is
    UNKNOWN, never OK — this module's own stated rule (see module docstring,
    "Absence of a check must not read as the check passing").
    """
    name = "Hook-command interpreter resolvability"
    from coordinator_core.content_root import read_content_root

    resolved_root = read_content_root()
    doc_candidates: List[tuple[Path, str]] = []
    content_root = content_root_for(resolved_root)
    if content_root is not None:
        doc_candidates.append((content_root / "hooks" / "hooks.json", "hooks.json"))
    doc_candidates.append((_config_dir() / "settings.json", "settings.json hooks block"))

    # interpreter basename -> count of hook command registrations using it.
    interpreters: dict = {}
    any_doc_readable = False
    for doc_path, _label in doc_candidates:
        if not doc_path.is_file():
            continue
        try:
            with doc_path.open("r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            # Unreadable/unparsable is already a `broken` finding under
            # layer 2 (hook registration); this layer only needs a resolvable
            # interpreter list and has nothing further to add for this doc.
            continue
        any_doc_readable = True
        for _event, _m_idx, _h_idx, argv, hook_type in _iter_hook_commands(doc):
            if hook_type != "command" or not argv:
                continue
            interpreter = os.path.basename(argv[0].replace("\\", "/")).lower()
            if interpreter.endswith(".exe"):
                interpreter = interpreter[: -len(".exe")]
            if not interpreter or _is_launcher_argv(argv):
                continue
            interpreters[interpreter] = interpreters.get(interpreter, 0) + 1

    if not any_doc_readable:
        return Layer(
            name,
            "unknown",
            [Finding("info", f"{name}: no readable hooks doc found — nothing to check.")],
        )
    if not interpreters:
        return Layer(name, "ok", [])

    findings: List[Finding] = []
    status = "ok"
    for interpreter, count in sorted(interpreters.items()):
        if shutil.which(interpreter) is None:
            status = "broken"
            findings.append(
                Finding(
                    "broken",
                    f"hook interpreter '{interpreter}' does not resolve on PATH — "
                    f"every hook command using it ({count}) fails open, so its guard(s) "
                    "are not running.",
                )
            )
    return Layer(name, status, findings)


def _interpreter_is_externally_managed(interpreter: str) -> bool:
    """PEP 668 marker next to the interpreter's stdlib, found from its realpath. Stats only."""
    real = Path(os.path.realpath(interpreter))
    prefix = real.parent.parent
    for libdir in (prefix / "Lib", prefix / "lib"):
        if (libdir / "EXTERNALLY-MANAGED").is_file():
            return True
        try:
            if any((sub / "EXTERNALLY-MANAGED").is_file() for sub in libdir.glob("python3.*")):
                return True
        except OSError:
            continue
    return False


def _check_engine_site_currency() -> Layer:
    """Layer 8 — does the hook interpreter still load yaml from the engine-site?

    Resolves `python3` (else `python`, as the hook wiring does) with `shutil.which` and asks
    `engine_interpreter.health` — file stats only, no spawn. A PEP-668 interpreter whose
    engine-site is missing, stamped for another minor, or without yaml is `broken`: its hooks
    fail open. An interpreter whose minor is unreadable is `unknown`, never a silent ok. An
    interpreter that is not externally managed needs no engine-site.
    """
    name = "Engine-site currency"
    from coordinator_core.install import engine_interpreter

    interpreter = shutil.which("python3") or shutil.which("python")
    if interpreter is None:
        return Layer(
            name,
            "unknown",
            [Finding("info", f"{name}: neither python3 nor python resolves on PATH — nothing to check.")],
        )
    # Only a PEP-668 interpreter needs an engine-site; decide that first, so a Windows
    # `python.exe` (no minor in its basename) is ok rather than an exit-1 `unknown`.
    if not _interpreter_is_externally_managed(interpreter):
        return Layer(name, "ok", [])
    result = engine_interpreter.health(interpreter)
    if result.status == "ok":
        return Layer(name, "ok", [])
    if result.status == "unknown":
        return Layer(
            name,
            "unknown",
            [Finding(
                "info",
                f"cannot read the python minor of '{interpreter}' from its realpath basename — "
                f"engine-site currency not checked; if it is externally managed, run {result.remedy} from the agent-klabauter checkout root.",
            )],
        )

    def fmt(m):
        return f"{m[0]}.{m[1]}" if m else "none"

    return Layer(
        name,
        "broken",
        [Finding(
            "broken",
            f"engine-site is {result.status} for externally-managed '{interpreter}' "
            f"(interpreter {fmt(result.interp_minor)}, engine-site stamp {fmt(result.stamp_minor)}) — "
            f"hooks importing yaml fail open; run {result.remedy} from the agent-klabauter checkout root.",
        )],
    )


def _check_install_drift() -> Layer:
    """Imports the install script from the content root and runs its manifest/step drift check."""
    name = "Install manifest and steps agree"
    from coordinator_core.content_root import read_content_root

    resolved_root = read_content_root()
    content_root = content_root_for(resolved_root) if resolved_root else None
    script = None if content_root is None else content_root / "lib" / "install" / "coordinator_install.py"
    if script is None or not script.is_file():
        return Layer(name, "ok", [])
    import importlib.util
    import sys

    spec = None
    try:
        spec = importlib.util.spec_from_file_location("_doctor_coordinator_install", script)
        module = importlib.util.module_from_spec(spec)
        # @dataclass under `from __future__ import annotations` resolves its module via sys.modules.
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        problems = module.check_manifest_drift()
    except Exception as exc:  # a broken install script is itself the finding
        return Layer(name, "broken", [Finding("broken", f"install drift check raised {exc!r} ({script}).")])
    finally:
        if spec is not None:
            sys.modules.pop(spec.name, None)
    findings = [
        Finding("broken", f"install drift: {p} — fix the manifest or the step in {script.name}.")
        for p in problems
    ]
    return Layer(name, "broken" if findings else "ok", findings)


def spotlight_advice(
    repos_root: Path, *, platform: Optional[str] = None, run=None
) -> Optional[str]:
    """Advice text when macOS Spotlight still indexes `repos_root`, else None.

    One `mdfind` probe on darwin only; any other host spawns nothing. A hit for AGENTS.md under the
    root means it is indexed. Advise-only: the exclusion list is root-owned behind SIP.
    """
    if (sys.platform if platform is None else platform) != "darwin":
        return None
    import subprocess

    runner = subprocess.run if run is None else run
    try:
        proc = runner(
            ["mdfind", "-onlyin", str(repos_root), "-name", "AGENTS.md"],
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    return (
        f"Spotlight still indexes {repos_root}; agent sessions churn thousands of files there and "
        "mds_stores/mdworker reindex them all. Exclude it: System Settings > Spotlight > "
        "Search Privacy > add that folder."
    )


def _check_spotlight_exclusion() -> Layer:
    name = "Spotlight excludes the repos root (macOS)"
    if sys.platform != "darwin":
        return Layer(name, "ok", [])  # root resolution can spawn `machine-local`; skip off darwin
    from coordinator_core.engine_root import coordinator_engine_root

    try:
        repos_root = Path(coordinator_engine_root()).parent
    except RuntimeError:
        return Layer(name, "ok", [])
    advice = spotlight_advice(repos_root)
    return Layer(name, "ok", [Finding("info", advice)] if advice else [])


BOX_IDENTITY_REMEDIATION = "python -m coordinator_core.ops.doctor --fix"


def _check_box_identity() -> Layer:
    """Does `<settings home>/state/group-em/box.json` carry a valid box id? Read-only: one open+read."""
    name = "Box identity (box.json)"
    from coordinator_core._settings_home import settings_home
    from coordinator_core.group_em.box_registry import LOCAL_BOX_ID, local_box_id

    home = settings_home()
    if local_box_id(home) != LOCAL_BOX_ID:
        return Layer(name, "ok", [])
    return Layer(
        name,
        "broken",
        [Finding(
            "broken",
            f"no valid box.json under {home / 'state' / 'group-em'} — cross-box grants and relay "
            f"addressing have no id to target; run {BOX_IDENTITY_REMEDIATION}.",
        )],
    )


def _fix_box_identity(fix_report: List[str]) -> None:
    """--fix action: mint `box-<uuid8>` into box.json once; an extant id is never rewritten."""
    from coordinator_core._settings_home import settings_home
    from coordinator_core.group_em.box_registry import LOCAL_BOX_ID, ensure_identity, local_box_id

    home = settings_home()
    if local_box_id(home) != LOCAL_BOX_ID:
        fix_report.append("--fix: box.json already carries a valid id — left as is.")
        return
    try:
        box_id = ensure_identity(home)
    except OSError as exc:
        fix_report.append(f"--fix: box identity mint FAILED ({type(exc).__name__}: {exc}).")
        return
    fix_report.append(f"--fix: minted box identity {box_id} in {home / 'state' / 'group-em' / 'box.json'}.")


def _check_settings_home_unmoved() -> Layer:
    """Report-only: a legacy settings directory not yet moved. Never broken, never touched by `--fix`."""
    name = "Settings home name"
    from coordinator_core.install.settings_home_report import (
        format_legacy_home_lines,
        legacy_home_report,
    )

    try:
        report = legacy_home_report()
    except (OSError, ValueError) as exc:
        return Layer(name, "unknown", [Finding("info", f"settings home state unreadable ({type(exc).__name__}: {exc}).")])
    if report is None:
        return Layer(name, "ok", [])
    return Layer(name, "ok", [Finding("info", "\n".join(format_legacy_home_lines(report)))])


def _check_retired_plugin() -> Layer:
    """Report-only: the plugin under its old name. Broken while Claude Code still lists it; never touched by `--fix`."""
    from coordinator_core.install.plugin_root_trust import RETIRED_MARKET, RETIRED_PLUGIN_KEY, retired_plugin_leftovers

    name = "Old coordinator-claude plugin"
    registered, copies = retired_plugin_leftovers(_config_dir())
    findings = []
    if registered:
        findings.append(Finding(
            "broken",
            f"{RETIRED_PLUGIN_KEY} is still listed in {', '.join(registered)}. The engine does not use it and it must "
            f"be removed: claude plugin uninstall {RETIRED_PLUGIN_KEY}, then claude plugin marketplace remove {RETIRED_MARKET}",
        ))
    if copies:
        findings.append(Finding("info", f"Unused copy of the old plugin, to be removed: {', '.join(copies)}"))
    return Layer(name, "broken" if registered else "ok", findings)


def _check_example_retrieval_repo_mcp_timeout() -> Layer:
    """Read-only: does each code-index entry of the user `.claude.json` carry the per-call MCP timeout?

    An absent file or entry is `ok` with a note (nothing to fence); an unreadable file is `unknown`.
    """
    name = "project-rag-mcp-timeout"
    from coordinator_core.install.example_retrieval_repo_mcp_timeout import (
        EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS,
        unfenced,
        user_claude_json_path,
        verdict,
    )

    path = user_claude_json_path()
    if not path.is_file():
        return Layer(name, "ok", [Finding("info", f"no client config at {path}; nothing to fence.")])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Layer(name, "unknown", [Finding("info", f"{path} unreadable ({type(exc).__name__}: {exc}).")])
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    result = verdict(servers if isinstance(servers, dict) else {})
    if result["status"] == "absent":
        return Layer(name, "ok", [Finding("info", f"no example-retrieval-repo entry in {path}; nothing to fence.")])
    if result["status"] == "ok":
        return Layer(name, "ok", [])
    return Layer(name, "broken", [Finding(
        "broken",
        f"{', '.join(unfenced(servers))} entry in {path} has no in-range timeout (1000..{EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS} ms; found "
        f"{result['timeout']!r}); a hung call blocks interactive sessions for the client default. "
        "Re-run scripts/setup.py (step project-rag-mcp-timeout) to stamp it.",
    )])


def _check_agy_runtime() -> Layer:
    """Read-only Agy runtime check: hooks.json, strict-valid agy-plugin (version + skills), and MCP entry.

    Quiet (OK with no findings) on boxes where Agy is neither installed nor enrolled.
    """
    name = "Agy runtime (hooks + plugin + MCP)"
    from coordinator_core._settings_home import home_dir, settings_home

    gemini_cfg = home_dir() / ".gemini" / "config"
    hooks_path = gemini_cfg / "hooks.json"
    mcp_path = gemini_cfg / "mcp_config.json"
    plugin_tree = settings_home() / "unimatrix" / "agy-plugin"

    enrolled = hooks_path.is_file() or plugin_tree.is_dir()
    if not enrolled and shutil.which("agy") is None:
        return Layer(name, "ok", [])
    if not enrolled:
        return Layer(name, "ok", [])

    findings: List[Finding] = []
    if not hooks_path.is_file():
        findings.append(Finding("broken", f"agy hooks.json missing at {hooks_path}; run setup.py --host agy --enroll-runtime."))
    else:
        try:
            hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            findings.append(Finding("broken", f"agy hooks.json unreadable/unparseable ({exc})."))
        else:
            entry = hooks_doc.get("unimatrix-agy-leg") if isinstance(hooks_doc, dict) else None
            if not isinstance(entry, dict) or not {"PreToolUse", "SessionStart", "PreInvocation"} <= set(entry):
                findings.append(Finding("broken", f"agy hooks.json at {hooks_path} lacks unimatrix-agy-leg hook events."))

    pjson = plugin_tree / "plugin.json"
    if not pjson.is_file():
        findings.append(Finding("broken", f"agy-plugin missing plugin.json at {pjson}; re-run --host agy --enroll-runtime."))
    else:
        try:
            manifest = json.loads(pjson.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            findings.append(Finding("broken", f"agy-plugin plugin.json unreadable/unparseable ({exc})."))
        else:
            if not isinstance(manifest, dict) or not manifest.get("version"):
                findings.append(Finding("broken", f"agy-plugin plugin.json at {pjson} has no version (fails `agy plugin validate --strict`)."))
            skills_dir = plugin_tree / "skills"
            if not skills_dir.is_dir() or not any(skills_dir.iterdir()):
                findings.append(Finding("broken", f"agy-plugin at {plugin_tree} has 0 skills (generated from wrong plugin root?)."))

    if not mcp_path.is_file():
        findings.append(Finding("broken", f"agy mcp_config.json missing at {mcp_path}; run setup.py --host agy --enroll-runtime."))
    else:
        try:
            mcp_doc = json.loads(mcp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            findings.append(Finding("broken", f"agy mcp_config.json unreadable/unparseable ({exc})."))
        else:
            servers = mcp_doc.get("mcpServers") if isinstance(mcp_doc, dict) else None
            if not isinstance(servers, dict) or servers.keys().isdisjoint(SERVERS):
                findings.append(Finding("broken", f"agy mcp_config.json at {mcp_path} lacks example-retrieval-repo entry."))

    return Layer(name, "broken" if findings else "ok", findings)


def run_doctor(
    fix: bool = False, kept_blobs_root: Optional[Path] = None
) -> tuple[DoctorReport, List[str]]:
    """`kept_blobs_root`: repo whose state/warp kept blobs are swept (git spawns); None sweeps nothing."""
    report = DoctorReport()
    report.layers.append(_check_sibling_resolution())
    report.layers.append(_check_hook_registration())
    report.layers.append(_check_foreign_platform_paths())
    report.layers.append(_check_kill_switch_marker())
    report.layers.append(_check_hook_generation_currency())
    report.layers.append(_check_shim_freshness())
    report.layers.append(_check_hook_interpreter_resolvability())
    report.layers.append(_check_engine_site_currency())
    report.layers.append(_check_install_drift())
    report.layers.append(_check_spotlight_exclusion())
    report.layers.append(_check_box_identity())
    report.layers.append(_check_settings_home_unmoved())
    report.layers.append(_check_retired_plugin())
    report.layers.append(_check_agy_runtime())
    report.layers.append(_check_example_retrieval_repo_mcp_timeout())
    from coordinator_core.ops.doctor_release_age import _check_release_age

    report.layers.append(_check_release_age())
    from coordinator_core.ops.doctor_staged_behind import staged_behind_layer

    report.layers.append(staged_behind_layer())
    from coordinator_core.ops.doctor_hook_receipts import hook_receipts_layer

    try:
        report.layers.append(hook_receipts_layer())
    except Exception as exc:
        report.layers.append(Layer("Codex hook failure receipts", "unknown", [Finding("info", f"{type(exc).__name__}: {exc}")]))
    from coordinator_core.ops.doctor_boot_banners import boot_banner_layers

    report.layers.extend(boot_banner_layers(_config_dir()))
    from coordinator_core.ops.doctor_kept_blobs import LAYER_NAME, kept_blobs_layer

    report.layers.append(
        kept_blobs_layer(Path(kept_blobs_root)) if kept_blobs_root else Layer(LAYER_NAME, "ok", [])
    )

    fix_report: List[str] = []
    if fix:
        _fix_bare_hook_commands(fix_report)
        _fix_stale_hook_generations(fix_report)
        _fix_box_identity(fix_report)
        # Layers were evaluated before the repairs; re-judge the one the repair changes.
        for i, layer in enumerate(report.layers):
            if layer.name == "Git-hook generation currency":
                report.layers[i] = _check_hook_generation_currency()

    return report, fix_report


def render_report(report: DoctorReport, fix_report: List[str]) -> str:
    lines: List[str] = []
    lines.append("coordinator doctor — layer health")
    lines.append("=" * 34)

    any_broken = False
    any_unknown = False
    for layer in report.layers:
        marker = {"ok": "OK", "broken": "BROKEN", "unknown": "UNKNOWN"}[layer.status]
        lines.append(f"[{marker:7}] {layer.name}")
        if layer.status == "broken":
            any_broken = True
        if layer.status == "unknown":
            any_unknown = True
        for finding in layer.findings:
            prefix = {"broken": "  ! ", "info": "  - ", "repaired": "  + "}[finding.severity]
            for sub_line in finding.message.splitlines():
                lines.append(prefix + sub_line)

    if fix_report:
        lines.append("")
        lines.append("Repairs attempted (--fix):")
        for line in fix_report:
            lines.append(f"  + {line}")

    lines.append("")
    if not any_broken and not any_unknown:
        lines.append("All layers healthy. Nothing to fix.")
    elif any_broken:
        lines.append("BROKEN layer(s) found above — hand-fix per the remediation line, "
                      "or re-run with --fix for the auto-repairable classes (bare hook commands, "
                      "stale prepare-commit-msg hooks, missing box identity).")
    else:
        lines.append("Some layer(s) could not be evaluated (UNKNOWN) — see above; "
                      "absence of a check is not the same as a clean result.")

    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    fix = "--fix" in argv

    root = None
    if "--kept-blobs-root" in argv:
        i = argv.index("--kept-blobs-root")
        root = Path(argv[i + 1]) if i + 1 < len(argv) else None
    report, fix_report = run_doctor(fix=fix, kept_blobs_root=root)
    print(render_report(report, fix_report))

    return 1 if not report.all_ok else 0


if __name__ == "__main__":
    sys.exit(main())
