"""
coordinator_core.ops.gen_claude_author_shim — Port of: gen-claude-author-shim.sh
(DoE b5a4192c, 2026-07-20).

Purpose: renders .claude/shell/claude-author-shim.sh — under CLAUDE_HOME when set,
else under the HOME env var, else under the expanded platform home — from the
coordinator template (the claude() shell-function wrapper that shadows the bare
`claude` command), then ensures exactly ONE sentinel-guarded source block exists in
the operator's interactive rc, selected from the SHELL env var (zsh picks
~/.zshrc, bash picks ~/.bashrc).

Spec backlink: coordinator-content-repo:pln-coordinator-maximalist-install-e73afa § C2
Port backlink: docs/plans/2026-07-16-bash-clean-slate-residual-migration.md

Idempotency:  safe to re-run — sentinel-guarded rc block, atomic writes; re-running
              when unchanged is a no-op.
Dry-run safe: --check-only renders to a discarded temp path, never touches live files.
Migration:    detects the legacy `# --- coordinator maximalist launch ---` block and
              surfaces a one-line migration note; does NOT silently rewrite it.
Override:     --rc <path> (or the DoE trampoline's COORDINATOR_SHIM_RC env passthrough)
              selects the rc directly (escape hatch when $SHELL detection is wrong).

Shell family: --shell bash|powershell (default: platform-derived — powershell on
              native Windows, bash everywhere else including MSYS; preserving all prior
              behaviour byte-for-byte) selects BOTH the wired rc line (bash:
              guarded `source`; powershell: guarded dot-source, see
              EXPECTED_SOURCE_LINE_POWERSHELL) and the rendered shim's
              filename (.sh vs .ps1) under the same .claude/shell/ directory.
              Explicit flag chosen over --rc-extension sniffing: --rc's value
              is frequently a caller-supplied override (env var, test fixture,
              non-standard path) with no reliable extension convention, so
              inference would be a guess dressed as detection. An explicit
              flag is unambiguous, matches how --rc/--template already work
              as explicit escape hatches, and keeps the no-flag default
              behaviour trivially unaffected.

Fresh-install surface: this module writes into the operator's live interactive rc
file and is exercised by `coordinator:install` on every fresh machine — a missed
edge here hard-fails a clean install (Family-I).

Negative-spec (faithful oracle reproduction):
    - The legacy-stopgap detector reads `$HOME/.bashrc` unconditionally — NOT
      `${CLAUDE_HOME:-$HOME}/.bashrc` — mirroring the bash oracle's literal `$HOME`
      reference. This is preserved verbatim, not a bug fix: the legacy block was
      hand-written directly under the real $HOME during the 2026-07-04 bringup,
      before CLAUDE_HOME existed as a concept.
    - Does NOT implement the bash >= 4 version guard from the oracle (DR-148
      defense-in-depth) — meaningless for a pure-Python module. Omitted intentionally.
    - Does NOT reimplement the shim template's body — copies the template bytes to
      the destination verbatim, exactly like the bash oracle's `cp`.
    - The rendered shim destination is a SOURCED file (never directly executed), so —
      unlike a git-hook/launcher port — no `os.chmod`/exec-bit preservation is needed
      on the atomic rewrite; the bash oracle's own `cp` (no `-p`) does not preserve
      the source template's mode bits either, so this is faithful, not a gap.

Windows portability: uses `tempfile.mkstemp(dir=tempfile.gettempdir())` for the
--check-only scratch file, NOT a hardcoded `/tmp` path (the oracle's own `mktemp
/tmp/...` would crash a clean Windows install where /tmp does not exist — this is a
platform-crash-class fix over the literal oracle, matching the identical fix already
applied in the sibling port gen_claude_author_launcher.py).

Transport-failure exit code note (porter-brief addendum § 3b): this module's own
exit codes are pure CLI-usage/business codes (0 success, 1 failure) — it has no
notion of a "transport" failure itself (no subprocess, no agent-klabauter-internal call).
The DoE-side trampoline's engine-root-resolution / import-failure path (a distinct,
outer transport-failure class) maps to a DEDICATED exit code 2 — never a reused
business rc — per addendum rule A3b, so `run_required`-style callers can tell
"the install step's own business logic failed" (1) apart from "the agent-klabauter engine
link is broken" (2).
"""

from __future__ import annotations

import filecmp
import os
import sys
import tempfile
from typing import List, Optional

from coordinator_core._settings_home import resolve_machine_local_cli
from coordinator_core.session.declared_writes import declare_write

_PROG = "gen-claude-author-shim.sh"

SENTINEL_BEGIN = "# --- coordinator claude-author shim [generated] ---"
SENTINEL_END = "# --- end coordinator claude-author shim ---"
LEGACY_MARKER = "# --- coordinator maximalist launch ---"
# The invariant lead-in shared by every observed hand-written variant of the
# marker line above -- real-world instances append a trailing comment/padding
# suffix (e.g. "... (DoE-resident plugin source) ----------------") after
# "launch", so detection matches this as a line PREFIX (after strip), never
# the full LEGACY_MARKER string as a whole-line equality check.
LEGACY_MARKER_PREFIX = "# --- coordinator maximalist launch"

EXPECTED_SOURCE_LINE = (
    '[ -f "${CLAUDE_HOME:-$HOME}/.claude/shell/claude-author-shim.sh" ] '
    '&& source "${CLAUDE_HOME:-$HOME}/.claude/shell/claude-author-shim.sh"'
)

# PowerShell counterpart of EXPECTED_SOURCE_LINE, selected by --shell powershell.
# Multi-line is fine: _extract_sentinel_body/_nonblank_join both operate over the
# whole sentinel body, not a single line. Mirrors the bash guard's semantics (only
# dot-source when the shim file exists, so a missing file never errors the
# profile) using $env:CLAUDE_HOME, falling back to $HOME exactly like the bash
# oracle's ${CLAUDE_HOME:-$HOME}.
EXPECTED_SOURCE_LINE_POWERSHELL = (
    "$__claude_author_shim_base = if ($env:CLAUDE_HOME) { $env:CLAUDE_HOME } else { $HOME }\n"
    '$__claude_author_shim_path = Join-Path $__claude_author_shim_base ".claude\\shell\\claude-author-shim.ps1"\n'
    "if (Test-Path $__claude_author_shim_path) { . $__claude_author_shim_path }"
)

SHELL_FAMILIES = ("bash", "powershell")

# Generator-provenance: writes the rendered shim under <CLAUDE_HOME|HOME>/
# .claude/shell/claude-author-shim.sh and wires a sentinel block into the
# operator's interactive rc (~/.bashrc or ~/.zshrc) -- entirely outside
# agent-klabauter's own tracked tree.
GENERATES = []


def _shim_filename(shell_family: str) -> str:
    return "claude-author-shim.ps1" if shell_family == "powershell" else "claude-author-shim.sh"


def _expected_source_line(shell_family: str) -> str:
    return EXPECTED_SOURCE_LINE_POWERSHELL if shell_family == "powershell" else EXPECTED_SOURCE_LINE

_USAGE = """\
Usage: gen-claude-author-shim.sh [OPTIONS]

Writes ~/.claude/shell/claude-author-shim.sh from the coordinator template and
ensures exactly one marked source block in the interactive rc file.

Options:
  --rc <path>         Target interactive rc file (overrides COORDINATOR_SHIM_RC
                      env var and $SHELL-based detection)
  --check-only        Validate without mutating any live file (renders to a
                      temp path, discards it, exits 0 on success)
  --template <path>   Template source path (required; the DoE trampoline always
                      passes it, and no local default is consulted)
  --shell <family>    Target shell family: "bash" (covers bash/zsh) or
                      "powershell" (selects the .ps1 shim path, the pwsh
                      profile as the rc target, and a dot-source wired line
                      instead of a bash source line).
                      Default: "powershell" on Windows outside MSYS,
                      "bash" everywhere else.
  -h, --help          Show this help and exit

Environment:
  COORDINATOR_SHIM_RC    Override target rc path (--rc flag takes precedence)
  CLAUDE_HOME            Claude home BASE directory, i.e. the parent of .claude/
                         (default: $HOME; shim lands at $CLAUDE_HOME/.claude/shell/)

Exit codes:
  0 -- success (shim written / rc wired / already-idempotent no-op, or a clean
       --check-only pass)
  1 -- any failure: unknown argument, missing --template value, template not
       found, rc sentinel block hand-modified, rc file uncreatable, or (from the
       DoE trampoline) engine-root/import resolution failure
"""


def _nonblank_join(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if line.strip() != "")


def _extract_sentinel_body(text: str, begin: str, end: str) -> str:
    lines: List[str] = []
    capturing = False
    for line in text.split("\n"):
        if line == begin:
            capturing = True
            continue
        if line == end:
            capturing = False
            continue
        if capturing:
            lines.append(line)
    return "\n".join(lines)


def _template_family_mismatch(tmpl_path: str, shell_family: str) -> Optional[str]:
    """Diagnostic when `tmpl_path` is unmistakably the OTHER shell family's
    template, else None.

    This generator copies template bytes VERBATIM but names the destination
    from `shell_family` (`_shim_filename`). Those two inputs come from
    different places — `--template` from the caller, `shell_family` from
    `--shell` or `_default_shell_family()` — and nothing reconciled them. A
    caller that hardcodes the `.sh` template and omits `--shell` therefore
    writes bash bytes into `claude-author-shim.ps1` on native Windows, where the
    default family is `powershell`. The profile then dot-sources a file of
    bash, and `claude()` is never defined: the operator gets a plugin-less
    session with the sentinel block present and correct, so every downstream
    check says the install is healthy.

    Detection is deliberately narrow — only an explicit opposite-family
    extension counts. Neutral or arbitrary template names (test fixtures pass
    them) are not second-guessed.
    """
    base = os.path.basename(tmpl_path).lower()
    wrong = {
        "powershell": (".sh.tmpl", "bash"),
        "bash": (".ps1.tmpl", "powershell"),
    }.get(shell_family)
    if not wrong:
        return None
    suffix, other = wrong
    if not base.endswith(suffix):
        return None
    return (
        f"--template is the {other} template ({base}) but the resolved shell family is "
        f"{shell_family}, which writes {_shim_filename(shell_family)}. "
        f"Template bytes are copied verbatim, so this would install {other} into a "
        f"{shell_family} shim. Pass the matching template, or --shell {other}."
    )


def _commented_out_source_lines(rc_text: str, expected_source_line: str) -> List[str]:
    """Lines in `rc_text` that are this generator's OWN wired source line,
    commented out — i.e. a deliberately DISABLED shim block.

    A disabled block and a never-installed rc are indistinguishable to the
    sentinel check: neither carries an exact `SENTINEL_BEGIN` line, so both
    report "sentinel absent" and both are silently repaired. They mean very
    different things to an operator. Disabling this block switches off EVERY
    coordinator surface for every session on the box, and nothing else detects
    it — coordinator's own SessionStart hooks cannot warn that coordinator
    failed to load, because they do not run when it does not load. The
    detector has to live out here, in the installer.

    Detection is exact, not heuristic: a line qualifies only when stripping its
    leading comment markers yields one of `expected_source_line`'s own
    non-blank lines verbatim. Prose that merely mentions the shim (a hand-
    written note in the operator's profile, including the remediation notes
    this generator's own diagnostics suggest) never matches.

    Spec backlink: docs/reference/interactive-launch-chain.md § 4.
    """
    wanted = {line.strip() for line in expected_source_line.split("\n") if line.strip()}
    found: List[str] = []
    for raw in rc_text.split("\n"):
        stripped = raw.strip()
        if not stripped.startswith("#"):
            continue
        if stripped.lstrip("#").strip() in wanted:
            found.append(raw.rstrip())
    return found


def _disabled_block_report(target_rc: str, evidence: List[str]) -> List[str]:
    lines = [
        f"WARNING: {target_rc} contains a DISABLED coordinator shim block "
        f"({len(evidence)} commented source line(s)).",
        "  While disabled, every session on this box runs without the coordinator plugin.",
    ]
    lines.extend(f"    {line}" for line in evidence)
    lines.append(f"  Delete those commented lines from {target_rc}; a live block is written below.")
    return lines


def _resolve_home() -> str:
    return (
        os.environ.get("HOME")
        or os.environ.get("USERPROFILE")
        or os.path.expanduser("~")
    )


def _resolve_claude_home_base() -> str:
    return os.environ.get("CLAUDE_HOME") or _resolve_home()


def _default_shell_family() -> str:
    if os.name == "nt" and not os.environ.get("MSYSTEM"):
        return "powershell"
    return "bash"


_UTF8_BOM = b"\xef\xbb\xbf"


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _my_documents_dir() -> Optional[str]:
    """[Environment]::GetFolderPath('MyDocuments'): follows OneDrive redirection.

    None off Windows, when unresolvable, or when HOME is an explicit redirect
    away from the real profile (a sandbox or test home passes --rc instead).
    """
    if os.name != "nt":
        return None
    home, profile = os.environ.get("HOME"), os.environ.get("USERPROFILE")
    if home and profile and not _same_path(home, profile):
        return None
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_PERSONAL = 5, SHGFP_TYPE_CURRENT = 0
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
            return buf.value
    except (AttributeError, OSError):
        pass
    return None


class _ProfileUnresolved(RuntimeError):
    """No PowerShell profile location can be detected; the caller names --rc."""


# (executable on PATH, profile folder under MyDocuments): pwsh 7, then Windows PowerShell 5.1.
_POWERSHELL_PROFILE_HOSTS = (("pwsh", "PowerShell"), ("powershell", "WindowsPowerShell"))


def _powershell_profile_path(folder: str = "PowerShell") -> str:
    """Profile path under the detected MyDocuments; raises _ProfileUnresolved, never guesses."""
    docs = _my_documents_dir()
    if not docs:
        raise _ProfileUnresolved(
            "cannot resolve the MyDocuments folder for the PowerShell profile; pass --rc <path>"
        )
    return os.path.join(docs, folder, "Microsoft.PowerShell_profile.ps1")


def _powershell_profile_paths() -> List[str]:
    """Profiles of every PowerShell host found on PATH (pwsh 7, 5.1)."""
    import shutil

    paths = [
        _powershell_profile_path(folder)
        for exe, folder in _POWERSHELL_PROFILE_HOSTS
        if shutil.which(exe)
    ]
    if not paths:
        raise _ProfileUnresolved("no PowerShell (pwsh or powershell) found on PATH; pass --rc <path>")
    return paths


def _check_rc(target_rc: str, expected_source_line: str) -> Optional[str]:
    """check-only report for one rc; returns the failure status row, None when fine."""
    if os.path.isfile(target_rc):
        with open(target_rc, "r", encoding="utf-8-sig", errors="replace") as fh:
            rc_text = fh.read()
        if SENTINEL_BEGIN in rc_text.split("\n"):
            body_trimmed = _nonblank_join(_extract_sentinel_body(rc_text, SENTINEL_BEGIN, SENTINEL_END))
            expected_trimmed = _nonblank_join(expected_source_line)
            if body_trimmed == expected_trimmed:
                print(
                    f"[check-only] rc {target_rc}: sentinel block present and "
                    "unmodified (would be no-op)",
                    file=sys.stderr,
                )
                return None
            print(
                f"[check-only] rc {target_rc}: sentinel block present but "
                "HAND-MODIFIED — would fail-loud",
                file=sys.stderr,
            )
            print(f"  Expected: {expected_trimmed}", file=sys.stderr)
            print(f"  Found:    {body_trimmed}", file=sys.stderr)
            return "claude_shim: failed in check-only validation (see stderr)"
        disabled = _commented_out_source_lines(rc_text, expected_source_line)
        if disabled:
            # A DISABLED block is a live misconfiguration: this box runs every
            # session without coordinator, so check-only fails on it.
            for line in _disabled_block_report(target_rc, disabled):
                print(f"[check-only] {line}", file=sys.stderr)
            return "claude_shim: check failed: shim block is disabled (see stderr)"
    print(f"[check-only] rc {target_rc}: sentinel absent — would add source block", file=sys.stderr)
    return None


def _wire_rc(
    target_rc: str, expected_source_line: str, shell_family: str, rc_encoding: str
) -> Optional[bool]:
    """Ensure the sentinel block in one rc. True = no-op, False = written, None = failed."""
    failed = "claude_shim: failed (see stderr for gen-claude-author-shim.py output)"
    if not os.path.isfile(target_rc):
        try:
            parent = os.path.dirname(target_rc)
            if parent:
                os.makedirs(parent, exist_ok=True)
            open(target_rc, "a", encoding=rc_encoding, newline="\n").close()
        except OSError as exc:
            print(f"{_PROG}: ERROR: Cannot create rc file: {target_rc}: {exc}", file=sys.stderr)
            print(failed)
            return None
        print(f"Created rc file: {target_rc}", file=sys.stderr)

    with open(target_rc, "r", encoding="utf-8-sig", errors="replace") as fh:
        rc_text = fh.read()

    if SENTINEL_BEGIN in rc_text.split("\n"):
        body_trimmed = _nonblank_join(_extract_sentinel_body(rc_text, SENTINEL_BEGIN, SENTINEL_END))
        expected_trimmed = _nonblank_join(expected_source_line)
        if body_trimmed == expected_trimmed:
            print(f"rc {target_rc}: sentinel block unchanged (no-op)", file=sys.stderr)
            if shell_family == "powershell":
                _ensure_utf8_sig(target_rc)
            return True
        print(f"ERROR: sentinel block in {target_rc} has been hand-modified.", file=sys.stderr)
        print(f"  Expected body: {expected_trimmed}", file=sys.stderr)
        print(f"  Found body:    {body_trimmed}", file=sys.stderr)
        print(
            f'  To reset: remove the block between "{SENTINEL_BEGIN}" and '
            f'"{SENTINEL_END}" from {target_rc} and re-run.',
            file=sys.stderr,
        )
        print(failed)
        return None

    disabled = _commented_out_source_lines(rc_text, expected_source_line)
    if disabled:
        for line in _disabled_block_report(target_rc, disabled):
            print(line, file=sys.stderr)
    tmp_rc = f"{target_rc}.tmp.{os.getpid()}"
    try:
        new_block = f"\n{SENTINEL_BEGIN}\n{expected_source_line}\n{SENTINEL_END}\n"
        with open(tmp_rc, "w", encoding=rc_encoding, newline="\n") as fh:
            fh.write(rc_text)
            fh.write(new_block)
        os.replace(tmp_rc, target_rc)
        declare_write(target_rc)
    except OSError:
        try:
            os.remove(tmp_rc)
        except OSError:
            print(f"skip: _wire_rc: os.remove(tmp_rc) failed: {sys.exc_info()[1]}", file=sys.stderr)
        print(failed)
        raise
    print(f"rc {target_rc}: source block added", file=sys.stderr)
    return False


def _shim_bytes(content: bytes, shell_family: str) -> bytes:
    """PS 5.1 reads BOM-less files as cp1252, which breaks parsing on non-ASCII
    bytes, so a PowerShell shim is always utf-8-sig."""
    if shell_family == "powershell" and not content.startswith(_UTF8_BOM):
        return _UTF8_BOM + content
    return content


def _ensure_utf8_sig(path: str) -> None:
    """Prefix a UTF-8 BOM on an existing file lacking one."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return
    if data.startswith(_UTF8_BOM):
        return
    tmp = f"{path}.bom.{os.getpid()}"
    with open(tmp, "wb") as fh:
        fh.write(_UTF8_BOM + data)
    os.replace(tmp, path)
    declare_write(path)


def _reload_hint(shell_family: str, target_rc: str) -> str:
    verb = "." if shell_family == "powershell" else "source"
    return f"{verb} {target_rc}"


def main(argv: List[str]) -> int:
    """CLI entry: arg parse, legacy-stopgap detect, render shim, wire rc source line.

    Emits a stdout ``claude_shim: <status>`` contract row on every exit path
    (Phase 7 install-status-table row), folding install.md's former if/echo
    wrapper directly into this CLI so the doc call collapses to one line
    (docs/plans/2026-07-23-skills-carry-no-code-extirpation.md § M3/D9).

    ``--graceful-skip-unresolved`` exits 0 with a ``skipped`` row (instead of
    attempting the write) when ``repos.content_root`` cannot be resolved via
    ``REPO_CONTENT_ROOT``/``machine-local`` — mirrors the install.md chain-order
    guard that used to live in the doc's own ``elif -n "${DOE_CLONE:-}"``
    branch. Has no effect under --check-only (its own validation contract is
    unchanged).

    Unrecognized argv tokens (other than a flag's own required value) are
    silently ignored — matches the pass-through-tolerant convention already
    established by the sibling install op ``register_coordinator_mirror``,
    needed so install.md can forward a whole ``${ARGUMENTS}`` blob (e.g.
    containing ``--non-interactive``/``--reconfigure``) without this
    generator failing on tokens meant for other install steps. Deliberate
    loosening from the prior strict fail-loud "Unknown argument" contract.
    """
    rc_override: Optional[str] = None
    check_only = False
    template_override: Optional[str] = None
    graceful_skip_unresolved = False
    shell_family = _default_shell_family()

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--rc":
            if i + 1 >= len(argv):
                print(f"{_PROG}: --rc requires a value. Run with --help for usage.", file=sys.stderr)
                return 1
            rc_override = argv[i + 1]
            i += 2
        elif arg == "--check-only":
            check_only = True
            i += 1
        elif arg == "--graceful-skip-unresolved":
            graceful_skip_unresolved = True
            i += 1
        elif arg == "--template":
            if i + 1 >= len(argv):
                print(f"{_PROG}: --template requires a value. Run with --help for usage.", file=sys.stderr)
                return 1
            template_override = argv[i + 1]
            i += 2
        elif arg == "--shell":
            if i + 1 >= len(argv):
                print(f"{_PROG}: --shell requires a value. Run with --help for usage.", file=sys.stderr)
                return 1
            shell_family = argv[i + 1]
            if shell_family not in SHELL_FAMILIES:
                print(
                    f'{_PROG}: --shell must be one of {", ".join(SHELL_FAMILIES)}, got '
                    f'"{shell_family}". Run with --help for usage.',
                    file=sys.stderr,
                )
                return 1
            i += 2
        elif arg in ("-h", "--help"):
            print(_USAGE, file=sys.stderr)
            return 0
        else:
            i += 1

    if graceful_skip_unresolved and not check_only:
        env_override = os.environ.get("REPO_CONTENT_ROOT", "")
        doe_resolved = bool(env_override)
        if not doe_resolved:
            from coordinator_core.machine_resolver import registry_get as _registry_get

            doe_resolved = bool(_registry_get("repos.content_root"))
            if not doe_resolved:
                import shutil

                ml_bin = resolve_machine_local_cli()
                if ml_bin is not None:
                    from coordinator_core.machine_local_spawn import run_bounded

                    result = run_bounded([ml_bin, "get", "repos.content_root"])
                    doe_resolved = (
                        result is not None and result.returncode == 0 and bool(result.stdout.strip())
                    )
        if not doe_resolved:
            print(
                "claude_shim: skipped (DoE clone unresolved — "
                "machine-local set repos.content_root <path>  then /coordinator:install)"
            )
            return 0

    if not template_override:
        print(
            f"{_PROG}: --template not supplied and no default resolvable "
            "(the DoE trampoline should always pass one explicitly).",
            file=sys.stderr,
        )
        print("claude_shim: failed (see stderr for gen-claude-author-shim.py output)")
        return 1

    tmpl_path = os.path.realpath(template_override)
    mismatch = _template_family_mismatch(tmpl_path, shell_family)
    if mismatch:
        print(f"{_PROG}: {mismatch}", file=sys.stderr)
        print("claude_shim: failed (template/--shell mismatch)")
        return 1
    if not os.path.isfile(tmpl_path):
        print(f"{_PROG}: Template not found: {tmpl_path}", file=sys.stderr)
        print("claude_shim: failed (see stderr for gen-claude-author-shim.py output)")
        return 1

    expected_source_line = _expected_source_line(shell_family)
    rc_encoding = "utf-8-sig" if shell_family == "powershell" else "utf-8"

    claude_home_base = _resolve_claude_home_base()
    claude_dir = os.path.join(claude_home_base, ".claude")
    shell_dir = os.path.join(claude_dir, "shell")
    shim_dest = os.path.join(shell_dir, _shim_filename(shell_family))

    # ---- detect legacy stopgap (faithful: reads $HOME/.bashrc, not CLAUDE_HOME) ----
    bashrc = os.path.join(_resolve_home(), ".bashrc")
    if os.path.isfile(bashrc):
        try:
            bashrc_text = open(bashrc, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            bashrc_text = ""
        if any(
            line.strip().startswith(LEGACY_MARKER_PREFIX) for line in bashrc_text.split("\n")
        ):
            print(
                f"NOTE (migration): legacy coordinator maximalist launch claude() block "
                f"detected in {bashrc}.",
                file=sys.stderr,
            )
            print("  This block is superseded by the new shim. To clean up, remove the", file=sys.stderr)
            print(
                f'  block between "{LEGACY_MARKER}" and its end marker from {bashrc}',
                file=sys.stderr,
            )
            print(
                "  (or run coordinator-uninstall when available — it handles this surface).",
                file=sys.stderr,
            )

    # ---- resolve target rc, first hit wins: the --rc flag, then the
    # COORDINATOR_SHIM_RC env var, then SHELL-based detection ----
    if rc_override:
        target_rcs = [rc_override]
    elif os.environ.get("COORDINATOR_SHIM_RC"):
        target_rcs = [os.environ["COORDINATOR_SHIM_RC"]]
    else:
        home = _resolve_home()
        if shell_family == "powershell":
            try:
                target_rcs = _powershell_profile_paths()
            except _ProfileUnresolved as exc:
                print(f"{_PROG}: {exc}", file=sys.stderr)
                print("claude_shim: failed (profile unresolved; pass --rc <path>)")
                return 1
        elif os.environ.get("MSYSTEM"):
            target_rcs = [os.path.join(home, ".bashrc")]
        else:
            shell_env = os.environ.get("SHELL", "")
            if shell_env.endswith("/zsh") or shell_env.endswith("/zsh.exe"):
                target_rcs = [os.path.join(home, ".zshrc")]
            elif shell_env.endswith("/bash") or shell_env.endswith("/bash.exe"):
                target_rcs = [os.path.join(home, ".bashrc")]
            else:
                print(
                    f'WARN: $SHELL="{shell_env or "<unset>"}" not recognised; defaulting to '
                    "~/.zshrc. Use --rc to override.",
                    file=sys.stderr,
                )
                target_rcs = [os.path.join(home, ".zshrc")]

    if check_only:
        tmp_fd, tmp_shim = tempfile.mkstemp(
            prefix="claude-author-shim-check.", dir=tempfile.gettempdir()
        )
        os.close(tmp_fd)
        shim_fresh = False
        try:
            with open(tmpl_path, "rb") as fh:
                content = _shim_bytes(fh.read(), shell_family)
            with open(tmp_shim, "wb") as fh:
                fh.write(content)
            shim_lines = content.count(b"\n")
            if os.path.isfile(shim_dest) and filecmp.cmp(tmp_shim, shim_dest, shallow=False):
                shim_fresh = True
                print(
                    f"[check-only] {shim_dest}: up to date ({tmpl_path}, {shim_lines} lines) (no-op)",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[check-only] Template valid: {tmpl_path} ({shim_lines} lines) -> "
                    f"would write to {shim_dest} (discarded)",
                    file=sys.stderr,
                )
        finally:
            try:
                os.remove(tmp_shim)
            except OSError:
                print(f"skip: main: os.remove(tmp_shim) failed: {sys.exc_info()[1]}", file=sys.stderr)
                pass

        for target_rc in target_rcs:
            failure = _check_rc(target_rc, expected_source_line)
            if failure:
                print(failure)
                return 1
        if shim_fresh:
            print(f"claude_shim: ready (no-op) ({shim_dest})")
            return 0
        print(f"claude_shim: check failed: {shim_dest} is stale or absent (would install)")
        return 1

    os.makedirs(shell_dir, exist_ok=True)
    tmp_fd, tmp_shim = tempfile.mkstemp(
        prefix=f"{os.path.basename(shim_dest)}.tmp.", dir=shell_dir
    )
    try:
        with open(tmpl_path, "rb") as fh:
            content = _shim_bytes(fh.read(), shell_family)
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(content)
        os.replace(tmp_shim, shim_dest)
        declare_write(shim_dest)
    except OSError:
        try:
            os.remove(tmp_shim)
        except OSError:
            print(f"skip: main: os.remove(tmp_shim) failed: {sys.exc_info()[1]}", file=sys.stderr)
            pass
        print("claude_shim: failed (see stderr for gen-claude-author-shim.py output)")
        raise
    print(f"Wrote shim: {shim_dest}", file=sys.stderr)

    all_noop = True
    # Not transactional: a failure on a later profile leaves earlier ones wired.
    for target_rc in target_rcs:
        status = _wire_rc(target_rc, expected_source_line, shell_family, rc_encoding)
        if status is None:
            return 1
        all_noop = all_noop and status
        print(
            f"Done. Open a new terminal (or run: {_reload_hint(shell_family, target_rc)}) "
            "for claude() to take effect.",
            file=sys.stderr,
        )
    print(f"claude_shim: {'ready (no-op)' if all_noop else f'installed ({shim_dest})'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
