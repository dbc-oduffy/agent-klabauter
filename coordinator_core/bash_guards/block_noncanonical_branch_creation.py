"""coordinator_core.bash_guards.block_noncanonical_branch_creation --
PreToolUse(Bash) guard closing the branch-creation-seam gap: a
Bash-typed `git checkout -b`/`git checkout -B`/`git switch -c`/`git switch
-C`/`git branch <name>` invocation whose target name is neither the
canonical daily-branch shape (`{owner}/{machine}/{today}`, legacy `work/` included, or a same-shape
lowercase span, per `coordinator_core.daily_branch.is_canonical_branch`) nor
one of a small sanctioned set of longlived prefixes is denied; the
policy point (`machine_profile.apply_guard_level`) keeps it a deny on an
author box and turns it into an advisory on a consumer box.
Registered CONFINEMENT_DENY, `fail_closed=True`.

Why this exists: `daily_branch.py`'s oracles are pure predicates with no
enforcement seam of their own -- something has to call `is_canonical_branch`
at the point a branch actually gets created, or the oracle is advisory only.
A stray `git checkout -b fix/foo` or `git branch closeout-notes` creates a
ref this fleet's daily-branch discipline never intended, and once created it
persists (branches are cheap to make, easy to forget). This guard is that
enforcement seam, scoped to the repos where the concurrent-session/Windows
case-collision hazard is real (see "REPO SCOPING" below) -- not a fleet-wide
ban.

Structural template: `block_worktree_creation.py` (same seam -- PreToolUse
Bash hard-deny, same envelope shape, same NO-IDENTITY-GATE posture: this
guard fires on every caller including the main-loop EM, no
`agent_id`/`agent_type` exemption). Deliberate contrast with THAT guard,
which is a fleet-wide ban on purpose: this guard's ban is NOT fleet-wide --
see "REPO SCOPING" below. Do not conclude from the worktree guard's
unscoped posture that scoping is optional here; it is the opposite lesson.

WHAT THIS DENIES -- creation forms only, discriminated by FLAG PRESENCE, not
subcommand name:
  `git checkout -b <name>` / `git checkout -B <name>`
  `git switch -c <name>` / `git switch -C <name>` / `git switch --create
  <name>` / `git switch --force-create <name>`
  `git branch <name>` / `git branch <name> <start-point>`
A `git branch` invocation carrying ANY flag other than the small, explicit
create-compatible allowlist (`_BRANCH_CREATE_COMPATIBLE_FLAGS`: `-f`/
`--force`, `-t`/`--track`/`--no-track` -- flags that can accompany a real
creation without changing what it does) is NOT treated as a creation form
and is left untouched -- this is an ALLOWLIST, not the enumerated
short-flag blocklist an earlier revision used (Review: coordinator:code-
reviewer P1, Finding 2 -- `-d`/`-D`/`-m`/`-M`/`--list`/`-l` alone missed
git's long-form spellings `--delete`/`--move`/`--copy`/`-c`/`-C` entirely,
misclassifying `git branch --delete stray-fix-branch` as a creation of
`stray-fix-branch` and denying a delete). Treating an UNRECOGNIZED
`git branch` flag as non-create (fail open) is the deliberately safer
direction: `is_canonical_branch` has no opinion on renames/deletes/lists,
and denying one of those is the single sharpest recorded do-not-re-import
in this corpus -- the retired bash hook this guard's lineage traces to
covered rename too, and that is exactly what made mid-span rename
collisions a hazard the fleet had to work around. Discriminating by flag
presence (not by inspecting which subcommand form was used) is what keeps
`git branch -m old new` / `git branch --delete old` safe even though both
lexically match "`git branch <name>`".

Target-name extraction goes through
`coordinator_core.bash_guards._command_tokenizer.resolve_command_positions`
(quote-aware, `;`/`&&`/`|`-segmented, env-assignment- and
wrapper-binary-peeling) -- never a first-segment-only parser -- so a
compound (`cmd && git checkout -b x`) or env-prefixed (`FOO=1 git checkout
-b x`) invocation is classified identically to the bare form.

THE CANONICAL-SHAPE PREDICATE. Keys off `is_canonical_branch`, never the
looser `is_allowed_branch` -- the latter accepts mixed case by design (it
exists so a REMEDIATION path can recognise "valid shape, wrong case" and
offer a rename), which would let `work/MACHINE-B/2026-07-13` sail through
at CREATION time and reintroduce the Windows case-insensitive-ref collision
hazard `is_canonical_branch` exists to close.

    SANCTIONED_LONGLIVED_PREFIXES = ("migration/", "release/", "feature/")

A name under one of these prefixes is NOT denied here -- it is not a daily
branch and `is_canonical_branch` correctly says no, but a sanctioned
longlived branch is a legitimate, deliberately-named exception, not a
mistake to block. (A separate advisory guard owns nudging these toward
sane naming; this module only exports the prefix tuple for that guard to
import -- it does not implement the advisory itself.)

FAIL OPEN ON A NAME THIS GUARD NEVER ACTUALLY SAW. Before running the
canonical-shape predicate, a target name that is empty (after stripping
whitespace), starts with `$`, or contains a backtick or `$(` is treated as
"not a deny" -- a normal predicate leg, not an exception handler. This
covers both the literal-unexpanded-variable case (`git checkout -b
"$BRANCH"` tokenizes to the literal 4-character string `$BRANCH`, which is
plainly not a real branch name this guard can evaluate) and the
command-substitution case where the substitution IS the whole name: `git
checkout -b "$(date +%F)"` classifies as target name `" "` (a lone space),
which the "empty after stripping" leg catches.

A PARTIAL substitution -- the substitution is only part of the literal,
e.g. `git checkout -b "work/machine-b/$(date +%F)"` -- is a DIFFERENT
shape the "whole name" checks above do not reach (Review: coordinator:
code-reviewer P1, Finding 1, confirmed empirically against the real
`resolve_command_positions`, not reasoned from this docstring):
`_extract_command_substitutions` neutralizes the recognized `$(...)`/
backtick span to a single space *before* tokenization ever runs, so by the
time a name reaches `_looks_unsafe` the substitution marker itself is
already gone -- neither `resolved.tokens` nor `resolved.raw_tokens` retain
a `$(`/backtick span at the substitution's original position (both are
derived from the SAME post-neutralization text), so there is no
structural signal left to key off. What survives instead is a
neutralization ARTIFACT in the extracted name's shape: the quoted form
(`"work/machine-b/$(date +%F)"`) yields `"work/machine-b/ "` (an internal/
trailing literal space -- `name != name.strip()`); the unquoted form
(`work/machine-b/$(date +%F)`) yields `"work/machine-b/"` (shlex splits at
the neutralizing space, truncating to a trailing `/`). `_looks_unsafe`
therefore also fails open on a name that differs from its own
`.strip()`'d form, or that starts/ends with `/` or contains `//` -- shapes
no legitimate git ref (canonical or longlived-prefixed) can ever have, so
this can only ever ADD fail-open coverage, never suppress a real deny.

Denying on any of these shapes would be denying a decision this guard
cannot actually evaluate, which is worse than staying silent -- the same
"fail open on maximal uncertainty, never manufacture a deny from a token
you cannot read" posture the shared tokenizer's own `UNRESOLVED` fallback
uses on unparseable input (a single `[cmd_text]`-shaped entry, which
structurally cannot match any of this guard's two-or-more-token creation
shapes either, so an unterminated-quote command passes through the same
way).

NEGATIVE SPEC -- `ResolvedCommand.confidence` is never read. Its own
docstring forbids wiring it to a guard verdict (it classifies the segment
HEAD token, e.g. "git", not an argument -- `git checkout -b "$BRANCH"`
comes back RESOLVED with `$BRANCH` sitting in `tokens`, so `confidence`
would tell this guard nothing useful about the argument it actually needs
to judge).

REPO SCOPING -- deliberate, and unlike the sibling worktree ban this is NOT
optional. Resolved via `resolve_git_root(payload cwd)` then gated on
`_is_hazard_repo(git_root)` (both imported, never re-implemented): if the
repo is not one this machine's fleet registry tracks (nor the `~/.claude`
meta-repo), `check()` returns allow BEFORE any name predicate runs. An
ordinary OSS-consumer clone has no daily-branch discipline to enforce and
no concurrent-multi-EM traffic creating the collision hazard this predicate
exists for -- `git checkout -b fix/foo` in a foreign repo must never be
denied. `_is_hazard_repo` already fails OPEN internally (any classification
error -> "not a hazard repo") and needs no additional try/except here.

NEGATIVE SPEC 2 -- no date/staleness comparison anywhere in this module.
`is_canonical_branch` is a pure SHAPE predicate; whether a branch's date
segment is stale is a completely different concern (`should_prompt_rename`,
elsewhere) that this creation-time guard has no business computing.
`coordinator_core.daily_day.local_day` is imported ONLY to render today's
date into the deny message's remediation text, never to compare against
the attempted branch name.

NEGATIVE SPEC 3 -- no override env var (PM ruling R4). This guard does not
append `operator_override_note`, and does not name
`COORDINATOR_OVERRIDE_BRANCH` anywhere, including in prose explaining that
it does not work: `_alternative_liveness._OVERRIDE_RE` would classify any
such mention as an offered OVERRIDE alternative and grade it DEAD (no such
variable is ever read), failing the liveness gate over a sentence that
existed only to say "there is no bypass."

NEGATIVE SPEC 4 -- no try/except in `check()`. Exception-routing policy
(crash-deny vs crash-swallow-as-allow) is the dispatcher's job, driven by
the registration's `fail_closed` flag, not this module's; catching and
silently allowing here would duplicate that contract instead of deferring
to it. This guard's registration carries `fail_closed=True`, so a `check()`
crash routes to a deny -- not a reason to add a try/except here.

Spec: docs/plans/2026-08-01-branch-creation-seam-guards.md, chunk C1.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards._command_tokenizer import (
    resolve_command_positions,
    token_matches_binary,
)
from coordinator_core.bash_guards._dialect import (
    Dialect,
    dialect_from_tool_name,
    expand_start_process_invocations,
    tokenize_command,
)
from coordinator_core.bash_guards._helpers import resolve_git_root
from coordinator_core.bash_guards.dispatch_checks import _is_hazard_repo
from coordinator_core._hook_envelope import _stamp
from coordinator_core.daily_branch import is_canonical_branch
from coordinator_core.daily_day import local_day
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.conservatism import SafeDirection, declares_safe_direction

CLASS = "hard-deny"
# Widened 2026-08-19 (subagent-boundary MATCHERS parity, see
# docs/reference/guard-tool-name-membership.md): this guard is registered
# CONFINEMENT_DENY/fail_closed=True (see module docstring) but fails OPEN
# on any name shape it cannot evaluate ("FAIL OPEN ON A NAME THIS GUARD
# NEVER ACTUALLY SAW" above) -- no spurious-deny risk from unparseable
# PowerShell input.
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 42

#: Longlived branch prefixes this guard deliberately does NOT deny -- see
#: module docstring "THE CANONICAL-SHAPE PREDICATE".
SANCTIONED_LONGLIVED_PREFIXES = ("migration/", "release/", "feature/")

#: invariant: admitted only where `_is_publish_mirror` holds; never add it to
#: SANCTIONED_LONGLIVED_PREFIXES.
PUBLISH_RELEASE_BRANCH = "candidate"

_PRE_FILTER_RE = re.compile(r"\b(checkout|switch|branch)\b")

#: ALLOWLIST of `git branch` flags that may accompany a genuine CREATION
#: invocation without changing its classification -- `-f`/`--force`
#: (overwrite-if-exists) and `-t`/`--track`/`--no-track` (upstream-tracking
#: mode set at creation time). ANY OTHER flag (rename, delete, copy, list,
#: or anything this project has not audited) routes to non-create/allow --
#: see module docstring "WHAT THIS DENIES". Deliberately an allowlist, not
#: a blocklist of known-non-create flags: a blocklist misses git's
#: long-form spellings (`--delete`, `--move`, `--copy`) and fails toward
#: "creation, deny" on any flag it hasn't enumerated, which is the wrong
#: direction -- Review: coordinator:code-reviewer P1, Finding 2.
_BRANCH_CREATE_COMPATIBLE_FLAGS = frozenset({"-f", "--force", "-t", "--track", "--no-track"})

_CHECKOUT_CREATE_FLAGS = frozenset({"-b", "-B"})
_SWITCH_CREATE_FLAGS = frozenset({"-c", "-C", "--create", "--force-create"})


def _looks_unsafe(name: str) -> bool:
    """True if `name` is not a real, readable branch-name literal this
    guard can evaluate -- see module docstring "FAIL OPEN ON A NAME THIS
    GUARD NEVER ACTUALLY SAW".

    The whitespace-artifact and slash-shape checks below catch a PARTIAL
    command substitution (the substitution is only part of the literal,
    e.g. `"work/machine-b/$(date +%F)"`) -- neither `resolved.tokens` nor
    `resolved.raw_tokens` retain a structural marker of the substitution by
    the time a name reaches here (`_extract_command_substitutions`
    neutralizes it to a space before tokenization), so this guard keys off
    the neutralization ARTIFACT left in the name's shape instead: an
    internal/trailing literal space (`name != name.strip()`, the quoted
    form) or a leading/trailing/doubled `/` (the unquoted form, where shlex
    splits at the neutralizing space and truncates to a trailing `/`). No
    legitimate git ref -- canonical or longlived-prefixed -- can ever have
    either shape, so this can only ever ADD fail-open coverage, never
    suppress a real deny. Confirmed empirically against the real
    `resolve_command_positions` for both the quoted and unquoted forms
    (Review: coordinator:code-reviewer P1, Finding 1)."""
    if not name or not name.strip():
        return True
    if name != name.strip():
        return True
    if name.startswith("$"):
        return True
    if "`" in name or "$(" in name:
        return True
    if name.startswith("/") or name.endswith("/") or "//" in name:
        return True
    return False


def _deny(name: str, configured_day_branch: Optional[str] = None) -> bool:
    """The canonical-shape predicate. See module docstring "THE
    CANONICAL-SHAPE PREDICATE".

    ``configured_day_branch`` (a `coordinator.dayBranch` designation, PM
    ruling 2026-09-22) is accepted verbatim, any shape — a repo whose day
    branch is harness-designated is not creating a rogue ref when a command
    names that exact branch.
    """
    if is_canonical_branch(name, configured_day_branch):
        return False
    if name.startswith(SANCTIONED_LONGLIVED_PREFIXES):
        return False
    return True


_REPO_ROOT_KEY_PREFIXES = ("repos.", "engine.working_repos.")


def _percolate_module(name: str):
    """Import `percolate.<name>` from whichever layout is present: the source
    tree (`coordinator/lib/percolate`) or a published engine, whose `lib/` is a
    top-level sibling of `coordinator_core/`."""
    import importlib

    try:
        return importlib.import_module("coordinator.lib.percolate." + name)
    except ImportError:
        lib = str(Path(__file__).resolve().parents[2] / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        return importlib.import_module("percolate." + name)


def _machine_local_registry() -> Dict[str, str]:
    """The machine-local registry as a flat key->value dict; `{}` on any
    failure. Resolved through the settings-home CLI, never relative to this
    module's own files (a published engine carries no `setup/`)."""
    try:
        rt = _percolate_module("resolve_target")
        bin_path = rt.resolve_machine_local_bin(Path(__file__).resolve().parents[2])
        return dict(rt._dump_registry(bin_path)) if bin_path else {}
    except Exception:  # noqa: BLE001 -- fail to the ordinary-tree refusal
        return {}


def _registry_mirror_values(registry: Dict[str, str], field: str) -> List[str]:
    """Non-empty `publish.mirrors.<key>.<field>` values."""
    prefix, suffix = "publish.mirrors.", "." + field
    return [
        value
        for key, value in registry.items()
        if key.startswith(prefix) and key.endswith(suffix) and value
    ]


_VERDICT_REGISTRY: Optional[Dict[str, str]] = None


def _registry() -> Dict[str, str]:
    """The registry dump held for the current `_is_publish_mirror` call, else a
    fresh `_machine_local_registry()`."""
    if _VERDICT_REGISTRY is not None:
        return _VERDICT_REGISTRY
    return _machine_local_registry()


def _target_dests(load_targets, setup: Path, portable: Optional[Path]) -> List[str]:
    """Dests of one `load_targets` call with an explicit portable file; a
    failing source yields `[]`."""
    try:
        with open(os.devnull, "w") as sink:
            rows = load_targets(setup, portable_targets_file=portable, err=sink)
    except Exception:  # noqa: BLE001 -- one source must not hide the rest
        return []
    return [r.split("|")[3] for r in rows if len(r.split("|")) > 3]


def _registered_publish_dests() -> List[str]:
    """Absolute dest paths of every registered publish destination, deduped by
    realpath: each machine-local `publish.mirrors.*.path`, plus the targets of
    the engine-relative `setup/` (when present), of each coordinator repo
    `setup/` the registry names (each with its own explicit portable file, so a
    `PORTABLE_TARGETS_FILE` override cannot shadow it), and of the override file
    itself. Per-source failures are skipped; an unresolvable registry never
    admits."""
    registry = _registry()
    dests = _registry_mirror_values(registry, "path")
    try:
        load_targets = _percolate_module("targets").load_targets
    except Exception:  # noqa: BLE001
        load_targets = None
    if load_targets is not None:
        setups = [Path(__file__).resolve().parents[2] / "setup"]
        setups += [
            Path(value) / "setup"
            for key, value in registry.items()
            if key.startswith(_REPO_ROOT_KEY_PREFIXES) and value
        ]
        seen_setups = set()
        for setup in setups:
            portable = setup / "publish-targets.portable"
            real = os.path.normcase(os.path.realpath(portable))
            if real in seen_setups or not portable.is_file():
                continue
            seen_setups.add(real)
            dests.extend(_target_dests(load_targets, setup, portable))
        override = os.environ.get("PORTABLE_TARGETS_FILE")
        if override:
            override_path = Path(override)
            dests.extend(
                _target_dests(load_targets, override_path.parent, override_path)
            )
    unique, seen = [], set()
    for dest in dests:
        key = os.path.normcase(os.path.realpath(dest))
        if key not in seen:
            seen.add(key)
            unique.append(dest)
    return unique


def _registered_publish_remotes() -> List[str]:
    """Remote URLs of every machine-local `publish.mirrors.*.remote`."""
    return _registry_mirror_values(_registry(), "remote")


def _normalize_origin(url: str) -> str:
    """Comparable form of a git remote URL: scheme, userinfo, `.git` suffix and
    trailing slashes dropped, scp-style `host:path` folded to `host/path`, lowercased."""
    text = url.strip()
    if not text:
        return ""
    text = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", text)
    text = re.sub(r"^[^@/]*@", "", text)
    if ":" in text.split("/", 1)[0]:
        text = text.replace(":", "/", 1)
    text = text.rstrip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    return text.rstrip("/").lower()


def _origin_url(path: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", path, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _is_publish_mirror(git_root: str) -> bool:
    """True iff `git_root` is a registered publish destination checkout (a
    resolved publish-target dest's own git root is it) or an isolated release
    clone sharing a registered mirror's `origin`. Called only after a
    would-deny verdict."""
    if not git_root:
        return False
    global _VERDICT_REGISTRY
    _VERDICT_REGISTRY = _machine_local_registry()
    try:
        dests = _registered_publish_dests()
        remotes = _registered_publish_remotes()
    finally:
        _VERDICT_REGISTRY = None
    if not dests and not remotes:
        return False
    root = os.path.normcase(os.path.realpath(git_root))
    dest_roots, seen_roots = [], set()
    for dest in dests:
        dest_root = resolve_git_root(dest)
        if not dest_root:
            continue
        real = os.path.normcase(os.path.realpath(dest_root))
        if real == root:
            return True
        if real not in seen_roots:
            seen_roots.add(real)
            dest_roots.append(dest_root)
    origin = _normalize_origin(_origin_url(git_root))
    if not origin:
        return False
    registered = {_normalize_origin(r) for r in remotes}
    registered.update(_normalize_origin(_origin_url(d)) for d in dest_roots)
    registered.discard("")
    return origin in registered


def _extract_checkout_switch_target(
    tokens: List[str], create_flags: frozenset
) -> Optional[str]:
    for i in range(2, len(tokens)):
        if tokens[i] in create_flags:
            return tokens[i + 1] if i + 1 < len(tokens) else None
    return None


def _extract_branch_target(tokens: List[str]) -> Optional[str]:
    """Return the target name for a `git branch ...` invocation, or `None`
    if this is not a creation form. See module docstring "WHAT THIS
    DENIES". Any flag NOT in `_BRANCH_CREATE_COMPATIBLE_FLAGS` (rename,
    delete, copy, list, or anything else this project has not audited)
    routes to `None` (non-create, allow) -- an allowlist so an
    unrecognized flag fails toward "not creation" rather than toward
    "creation, deny"."""
    args = tokens[2:]
    if any(tok.startswith("-") and tok not in _BRANCH_CREATE_COMPATIBLE_FLAGS for tok in args):
        return None
    positional = [tok for tok in args if not tok.startswith("-")]
    if not positional:
        return None
    return positional[0]


def _classify_segment(
    tokens: List[str], configured_day_branch: Optional[str] = None
) -> Optional[str]:
    if len(tokens) < 2:
        return None
    if not token_matches_binary(tokens[0], "git"):
        return None

    subcmd = tokens[1]
    if subcmd == "checkout":
        name = _extract_checkout_switch_target(tokens, _CHECKOUT_CREATE_FLAGS)
    elif subcmd == "switch":
        name = _extract_checkout_switch_target(tokens, _SWITCH_CREATE_FLAGS)
    elif subcmd == "branch":
        name = _extract_branch_target(tokens)
    else:
        return None

    if name is None or _looks_unsafe(name):
        return None
    if not _deny(name, configured_day_branch):
        return None
    return name


def _canonical_example(today: str) -> str:
    """Resolve today's concrete canonical branch name for the deny
    message's remediation text -- e.g. `alice/machine-b/2026-08-01` -- via
    `compute_owner` and `compute_machine` (the same live
    resolvers `workday-start-day-branch-resolve.py` uses to build
    `{owner}/{machine}/{date}`). Degrades to the `<owner>/<machine>/{today}`
    template if the machine component cannot be resolved for any reason.

    Called ONLY from `_advisory_reason`, after `_deny`'s fire/no-fire verdict
    is already decided -- this never influences whether the guard denies
    (see module docstring "NEGATIVE SPEC 2")."""
    try:
        from coordinator_core.daily_branch import day_branch_name
        from coordinator_core.machine_resolver import compute_machine, compute_owner

        machine = compute_machine()
        owner = compute_owner()
    except Exception:  # noqa: BLE001 -- message-text-only, fail open to the template
        machine = owner = None
    if not machine or not owner:
        return f"<owner>/<machine>/{today}"
    return day_branch_name(owner, machine, today)


def _advisory_parts(name: str) -> "tuple[str, str]":
    """Return (reason text, canonical branch name) for one refusal."""
    canonical = _canonical_example(local_day())
    return (
        "`%s` is not canonical -- daily-branch discipline "
        "requires `{owner}/{machine}/{date}` (or a longlived prefix: "
        "`migration/`, `release/`, `feature/`).\n\n"
        "Use instead:\n"
        "  `git checkout -b %s`\n"
        "  a sanctioned longlived prefix, if genuinely longlived (PM/EM call)\n\n"
        "The publish release branch `%s` is sanctioned only inside a "
        "registered publish mirror or isolated release clone "
        "(`setup/publish-targets.portable`); create it there, not in this tree."
    ) % (name, canonical, PUBLISH_RELEASE_BRANCH), canonical


def _advisory_reason(cmd: str, name: str) -> str:
    del cmd
    return _advisory_parts(name)[0]


def _deny_record(name: str) -> Any:
    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord,
        EscalationRoute,
        ReadyCommand,
    )

    reason, canonical = _advisory_parts(name)
    return AlternativeRecord(
        verdict_kind="deny",
        guard_name="block-noncanonical-branch-creation",
        summary=reason,
        members=(
            ReadyCommand(text="git checkout -b %s" % canonical),
            EscalationRoute(
                report_what="the branch name you need",
                authorize_what="a longlived branch prefix",
            ),
        ),
        em_text=_stamp(reason),
    )


@declares_safe_direction(
    SafeDirection.FALL_BACK,
    because=(
        "advising against a branch name this guard cannot confidently read "
        "-- an empty/unresolved literal, or the neutralization artifact a "
        "partial command substitution leaves behind (see 'FAIL OPEN ON A "
        "NAME THIS GUARD NEVER ACTUALLY SAW') -- risks flagging a genuinely "
        "canonical daily branch whose date segment was computed via "
        "'$(date +%F)' as noncanonical; staying silent when the name "
        "can't be evaluated is the direction that can never misfire "
        "against a legitimate branch"
    ),
    anchor=lambda result: result is None,
)
def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    # Deliberately no try/except -- fail-CLOSED-on-exception is the
    # dispatcher's job for a CLASS = "hard-deny" guard (see module
    # docstring "NEGATIVE SPEC 4").
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None

    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd:
        return None
    cmd = cmd.replace("\r", "")

    if not _PRE_FILTER_RE.search(cmd):
        return None

    git_root = resolve_git_root(payload.get("cwd"))
    if not _is_hazard_repo(git_root or ""):
        return None

    # Dialect-aware Start-Process expansion (C8,
    # pln-the-destructive-core-learns-the-she): this entry's `matchers`
    # already declares `COMMAND_TOOL_NAMES` but `resolve_command_positions`
    # is a Bash-shaped tokenizer with no PowerShell awareness, so a
    # `Start-Process git -ArgumentList 'checkout','-b','fix-thing'`
    # invocation resolves to a segment headed by `Start-Process`, never
    # `git`, and `_classify_segment` below never even reaches the name
    # predicate -- even though the base `git checkout -b` argv is
    # byte-identical across dialects. Fails OPEN by construction (see
    # `MATCHERS` comment above), so this is a missed deny, never a
    # spurious one. Same narrow fix as the sibling deny-capable entries:
    # for a PowerShell payload only, tokenize via `_dialect.tokenize_
    # command` and run the SAME `expand_start_process_invocations` pass,
    # then rejoin the expanded tokens back into text so `resolve_command_
    # positions` (unchanged, still exercised byte-for-byte on the BASH leg)
    # sees the target's real argv in command position. A PowerShell parse
    # failure leaves `cmd` untouched.
    _bncbc_dialect = dialect_from_tool_name(payload.get("tool_name"))
    if _bncbc_dialect is Dialect.POWERSHELL:
        _bncbc_ps_tokens = tokenize_command(
            cmd, _bncbc_dialect, guard_name="block-noncanonical-branch-creation"
        )
        if _bncbc_ps_tokens is not None:
            cmd = " ".join(expand_start_process_invocations(_bncbc_ps_tokens))

    from coordinator_core.daily_branch import read_configured_day_branch

    configured_day_branch = read_configured_day_branch(git_root) if git_root else None

    for resolved in resolve_command_positions(cmd):
        name = _classify_segment(resolved.tokens, configured_day_branch)
        if name is not None:
            if name == PUBLISH_RELEASE_BRANCH and _is_publish_mirror(git_root or ""):
                continue
            return _deny_record(name)

    return None
