"""Enumerate and verify the settings-home post-condition.

docs/plans/2026-08-17-machine-first-install-surface.md § C5: today the
settings home (``~/.agent-coordinator-settings``) is populated *emergently*
-- ``bin/`` forwarders, ``.percolate-identity``, and the machine-local
registry each land via their own install step, with
no single verified statement that the settings home is complete. This module
is that statement: it enumerates what a correct settings home contains and
checks presence, not intent, so ``scripts/setup.py``'s report line and the
``agent-klabauter.settings_home.complete`` doctor probe (bin/agent-klabauter-doctor-probe.py)
share one oracle instead of two that can drift apart.

A forwarder COUNTS only when its body is the one this agent-klabauter root's
installer writes (`forwarder_body_is_ours`) OR, for exactly the
`coordinator-invoke` slot, when the native warm-engine door has legitimately
claimed that bare name instead (`_is_door_owned_forwarder_slot`) OR, for a
member the installer delivers by BYTE COPY rather than as a generated
trampoline, when the installed bytes are this root's source file's bytes
(`_byte_copied_body_matches_source`) -- see each function's own docstring for
why these are distinct, verified states and not a suppression of the check. Settings-home `bin/` is one directory every
engine root on the box installs into: a run rooted at the published mirror
lands its own forwarder set there, prunes the names its tree does not carry,
and leaves bodies importing `_resolve_agent_klabauter`. An existence-only
count reports that state green -- it was green on machine-b on 2026-08-22
while four names were absent and the other 390 resolved through a different
root's shim.

Input, not invention -- state precedence explicitly. Coordinator-content-repo
(coordinator-claude) already declares the settings-home post-condition:

- ``coordinator-claude coordinator/docs/wiki/machine-local-registry.md``
  §4e / its settings-home inventory row (line ~837) names the top-level
  namespace: ``machine-local/`` (TOML registry), ``bin/`` (resolver family),
  ``coordinator-whoami/`` (retired here: absent passes, present is residue),
  ``.coordinator-venv/``, ``settings-manifest.md``.
  Presence is checked for all six; ``.coordinator-venv/`` is DEMANDED only
  while a machine-local interpreter pin still names it -- agent-klabauter installs it
  only under ``--allow-venv-fallback``. See ``_FIXED_MEMBERS``.
DoE's declaration is authoritative for those six members' PURPOSE; this
module only checks their PRESENCE. It is additive-only -- it appends the one
member agent-klabauter itself is responsible for installing
(``.percolate-identity``, `scripts/setup.py :: install_percolate_identity`)
and never redefines what DoE already named. If DoE's declaration and this
list ever disagree about a shared path, DoE's wins -- this module asserts no
competing definition of its own.

Generator, not a hand-list, for the member that actually churns: the ``bin/``
forwarder set is not copied here by name. ``expected_forwarders()`` calls
``coordinator_core.install.substrate._derive_agent_helper_target_map`` --
the exact function ``_install_bin_resolvers`` uses to decide what to
install -- against the live ``coordinator/bin/`` directory listing, so a CLI
added there reaches this check with no edit here. The fixed six-entry
top-level shape above is NOT generator-derived (DoE ships it as wiki prose,
not a machine-readable manifest) and is a known, named limitation: its
oracle is human transcription of the two DoE citations above, not code.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from coordinator_core.install.write_surface import ShapedClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.install.door_install import (
    BARE_FORWARDER_NAME,
    DOOR_INSTALLED_NAME,
    DoorInstallError,
    ImageCurrencyAudit,
    audit_installed_image_currency,
    is_door_installed,
    is_native_image,
    launcher_is_installable,
    renamed_script,
    name_gets_door_image,
)
from coordinator_core.warm.door import build as door_build
from coordinator_core.install.engine_root_for_install import resolve_engine_root_for_install
from coordinator_core.install.substrate import (
    _AGENT_FORWARDER_MARKER,
    _read_native_forwarder_manifest_state,
    rm_family_names,
    rm_family_not_found_message,
    BYTE_COPIED_BIN_SOURCES,
    _derive_agent_helper_target_map,
)
from coordinator_core.machine_resolver import registry_get

# (label, relative_path, kind, source, required) -- the DoE-declared top-level
# shape plus agent-klabauter's one additive member. kind is "dir" or "file".
#
# The `required` column is the DECLARED baseline. One member overrides it at
# check time: `.coordinator-venv`, whose requirement is CONDITIONAL on whether
# the venv is actually this machine's resolved coordinator interpreter --
# `_venv_is_the_resolved_interpreter` is that predicate.
#
# Why conditional and not simply optional: the venv is reachable only via the
# break-glass `--allow-venv-fallback`, required on every run with no automatic
# or prior-consent path (INSTALL.md § Dependency provisioning item 5; DR-307,
# DR-317), so demanding it unconditionally made a correct machine-first install
# permanently incomplete. But a box that DID exercise the fallback has registry
# pins aimed into that venv, and there its absence is a broken interpreter pin,
# not a clean state -- flat-optional would go quiet on exactly the box where the
# member is load-bearing. Evidence this is a live shape and not a hypothetical:
# the coordinator-doctor sentinel run of 2026-08-12 (verdict GREEN) recorded
# `invoking_path` as `<settings-home>/.coordinator-venv/bin/python`; ten days
# later the machine-first path installs under the machine-level general pin and
# no producer creates the venv at all.
#
# DoE's inventory row still names the member unconditionally; that is DoE's
# surface to reconcile, and this file asserts no competing definition of its
# PURPOSE -- only when agent-klabauter's own completeness check has grounds to demand it.
#: Settings-home-relative path of the break-glass venv. Named once: the
#: conditional-requirement predicate and the inventory row must not drift.
_VENV_REL = ".coordinator-venv"

#: The registry keys that can aim an interpreter into that venv.
#: `coordinator.whoami_python` is the pointer the venv builder itself owns;
#: `coordinator.python` is the general pin an operator may have aimed there.
#: Both, because either one naming the venv makes its absence a broken pin.
_VENV_PIN_KEYS = ("coordinator.whoami_python", "coordinator.python")

_FIXED_MEMBERS: tuple[tuple[str, str, str, str, bool], ...] = (
    (
        "machine-local/ (TOML registry dir)",
        "machine-local",
        "dir",
        "DoE machine-local-registry.md §4e settings-home inventory",
        True,
    ),
    (
        "bin/ (resolver family + agent-helper forwarders)",
        "bin",
        "dir",
        "DoE machine-local-registry.md §4e settings-home inventory",
        True,
    ),
    (
        # NOT REQUIRED: the package is RETIRED and nothing in the install chain
        # creates it. `scripts/setup.py`'s own module docstring states there is
        # no `coordinator_whoami` provisioning step and that its absence is
        # "deliberately absent, not lost". Requiring it made every clean install
        # end on a FAIL for a directory we removed on purpose, printed directly
        # above "setup: complete" — a mixed signal that left a first-time
        # installer unable to tell whether the install had worked
        # (klabauter#1, macOS 15.5).
        #
        # Demoted rather than deleted: the citation below is DoE's inventory
        # spec, and if §4e still names this member then their spec and our
        # retirement disagree. Deleting the row here would hide that
        # disagreement instead of surfacing it. Memo'd to DoE; delete the row
        # once §4e drops it.
        "coordinator-whoami/ (RETIRED — absent is the pass; the install removes it)",
        "coordinator-whoami",
        "dir",
        "DoE machine-local-registry.md §4e settings-home inventory "
        "(retired agent-klabauter-side; see scripts/setup.py module docstring)",
        False,
    ),
    (
        ".coordinator-venv/ (required only while an interpreter pin names it)",
        _VENV_REL,
        "dir",
        "DoE machine-local-registry.md §4e settings-home inventory; "
        "agent-klabauter INSTALL.md § Dependency provisioning item 5 (--allow-venv-fallback)",
        False,
    ),
    (
        "settings-manifest.md",
        "settings-manifest.md",
        "file",
        "DoE machine-local-registry.md §4e settings-home inventory",
        True,
    ),
    (
        ".percolate-identity (publish-audit settings; only needed to publish, a consumer box skips it)",
        ".percolate-identity",
        "file",
        "agent-klabauter scripts/setup.py :: install_percolate_identity (additive, not a DoE member)",
        True,
    ),
)


#: Members whose presence is residue of a retired package, not a pass.
_RETIRED_MEMBER_RELS = frozenset({"coordinator-whoami"})


@dataclass
class SettingsHomeMember:
    label: str
    path: Path
    kind: str
    present: bool
    source: str
    required: bool = True
    #: A retired member: ABSENT is the pass, present is residue.
    retired: bool = False
    remedy: str = ""


@dataclass
class SettingsHomeReport:
    settings_home_path: Path
    members: list[SettingsHomeMember] = field(default_factory=list)
    forwarder_expected: int = 0
    forwarder_present: int = 0
    forwarder_missing: list[str] = field(default_factory=list)
    forwarder_unverified: list[str] = field(default_factory=list)
    forwarder_door_owned: list[str] = field(default_factory=list)
    forwarder_byte_copied: list[str] = field(default_factory=list)
    forwarder_derivation_error: str | None = None
    #: Names `expected_forwarders` derived but the installer correctly never
    #: installs against the resolved engine root -- publish-excluded names,
    #: and on Windows publish-renamed ones. Excluded from `forwarder_expected`
    #: and never counted `forwarder_missing`; kept here so a genuinely
    #: missing name is never silently folded into this bucket by mistake.
    forwarder_excluded: list[str] = field(default_factory=list)
    #: Names whose native door image is present but is NOT the build this
    #: tree ships -- see `check_settings_home`'s currency paragraph.
    door_image_stale: list[str] = field(default_factory=list)
    #: Set when the currency question could not be asked at all (no readable
    #: prebuilt). Never collapsed into "no stale images".
    door_image_audit_error: str | None = None
    #: Names (C5) whose door-owned verification consulted a native-forwarder
    #: manifest read this run could not trust (unreadable/malformed side
    #: file) -- "unmeasured", distinct from a validly-read manifest simply
    #: not naming the slot ("none installed"). A name here that also lands
    #: in `forwarder_unverified` is reported as unverified BECAUSE the
    #: measurement failed, not because the forwarder is corrupt.
    native_forwarder_manifest_unmeasured: list[str] = field(default_factory=list)

    @property
    def fixed_missing(self) -> list[SettingsHomeMember]:
        """Members that are REQUIRED and absent -- the ones that make the
        settings home incomplete. An optional member's absence is enumerated
        in `members` and reported, never counted here (see `_FIXED_MEMBERS`)."""
        return [m for m in self.members if m.required and not m.present]

    @property
    def complete(self) -> bool:
        if self.forwarder_derivation_error is not None:
            return False
        return (
            not self.fixed_missing
            and not self.forwarder_missing
            and not self.forwarder_unverified
            and not self.door_image_stale
        )


_RM_SHIM_SOURCE = "agent-klabauter coordinator_core/install/substrate.py :: _install_bin_resolvers, rm_family"


def resolver_shim_members(
    settings_home_path: Path, engine_root: "Path | None"
) -> list["SettingsHomeMember"]:
    """One required member per resolver shim the ENGINE tree installs, named by
    `rm_family_names(engine_root)`. A tree with no shim by shape yields one
    absent member carrying the reason, never a guessed name. An unresolved root
    yields none: the question is unanswerable, and the install check reports the
    missing engine root itself. `engine_root` is the registered engine, never the
    agent-klabauter tree."""
    if engine_root is None:
        return []
    names = rm_family_names(engine_root)
    if not names:
        return [
            SettingsHomeMember(
                label=rm_family_not_found_message(engine_root),
                path=settings_home_path / "bin",
                kind="file",
                present=False,
                source=_RM_SHIM_SOURCE,
                required=True,
            )
        ]
    return [
        SettingsHomeMember(
            label=f"bin/{n} (resolution shim every forwarder imports)",
            path=settings_home_path / "bin" / n,
            kind="file",
            present=(settings_home_path / "bin" / n).is_file(),
            source=_RM_SHIM_SOURCE,
            required=True,
        )
        for n in names
    ]


_STATIC_FAMILY_SOURCE = (
    "agent-klabauter coordinator_core/install/resolver_family.py :: missing_forms, "
    "written by substrate._install_bin_resolvers"
)


def static_family_members(
    settings_home_path: Path, engine_root: "Path | None", *, is_windows: "bool | None" = None
) -> list["SettingsHomeMember"]:
    """One required member per (reserved name, required form) of the static resolver
    family under `<settings-home>/bin`; a missing one carries `remedy_command(engine_root)`.
    `is_windows` defaults to `os.name == "nt"`."""
    from coordinator_core.install import resolver_family

    if is_windows is None:
        is_windows = os.name == "nt"
    bin_dir = settings_home_path / "bin"
    remedy = resolver_family.remedy_command(engine_root)
    members: list[SettingsHomeMember] = []
    for name in sorted(resolver_family.expected_names(engine_root)):
        for form in resolver_family.required_forms_for(name, is_windows):
            path = bin_dir / f"{name}{form}"
            members.append(
                SettingsHomeMember(
                    label=f"bin/{name}{form} (static resolver family)",
                    path=path,
                    kind="file",
                    present=path.exists(),
                    source=_STATIC_FAMILY_SOURCE,
                    required=True,
                    remedy=remedy,
                )
            )
    return members


def expected_forwarders(agent_klabauter_root: Path) -> dict[str, str]:
    """The live-derived installed-name -> on-disk-target map, straight from
    the same function `_install_bin_resolvers` uses. Not a hand-list --
    see module docstring.

    `_derive_agent_helper_target_map` `print()`s a WARNING line straight to
    stdout on a legacy extensionless/`.py`-twin collision (a legal, already-
    tolerated on-disk shape -- see that function's own docstring). Its other
    caller (`install_bin_forwarders`) runs it inside a subprocess whose
    stdout is printed conditionally, so that's harmless there; this module's
    own caller, `_run_probe_settings_home_complete`
    (bin/agent-klabauter-doctor-probe.py), emits a pure-JSON envelope on stdout by
    contract -- an unswallowed print here would corrupt that JSON. Swallow
    it at the call site rather than changing the shared derivation
    function's behavior for its other, JSON-agnostic caller.
    """
    agent_bin = agent_klabauter_root / "coordinator" / "bin"
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return _derive_agent_helper_target_map(agent_bin)


def forwarder_body_is_ours(path: Path, target: str) -> bool:
    """True iff `path` holds the forwarder THIS agent-klabauter root's installer
    writes for `target` -- the marker line every generated body carries
    (`substrate._AGENT_FORWARDER_MARKER`, interpolated from the same
    constant `_write_agent_forwarder` emits, so the two cannot drift) plus
    the `exec_cli` call naming this root's on-disk target filename.

    Existence alone is not the post-condition. A settings-home `bin/` is a
    single directory that every engine root on the box installs into, and a
    forwarder written from a DIFFERENT root imports that root's resolution
    shim (`_resolve_agent_klabauter` rather than `_resolve_agent_klabauter`) or
    execs a renamed target -- a file that exists, satisfies an
    existence-only count, and rc=1s on invocation.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return _AGENT_FORWARDER_MARKER in text and f'exec_cli("{target}")' in text


def _byte_copied_body_matches_source(
    installed_name: str, path: Path, agent_klabauter_root: Path
) -> bool:
    """True iff `installed_name` is a BYTE-COPIED bin member
    (`substrate.BYTE_COPIED_BIN_SOURCES`) and the installed file's bytes are
    exactly the source's bytes (`claude-author`: the registered engine's
    wrapper, `_shared.claude_author_wrapper_source`).

    Why a second verification arm and not a suppression: `forwarder_body_is_ours`
    verifies the shape of a GENERATED trampoline -- the marker line plus the
    `exec_cli("<target>")` call. A byte copy carries neither and can never carry
    them: the delivery mechanism is a byte copy of the source file, so the
    installed body IS the source. `claude-author` is that shape on POSIX --
    `maximalist`'s Step 3.5b owns its body (the forwarder loop never overwrites
    a present one) and lands the wrapper source at `<settings-home>/bin/claude-author`.

    Same discipline as `_is_door_owned_forwarder_slot`: a NAMED member in a
    KNOWN-different delivery shape gets its own positive verification, never a
    pass-by-default. The comparison is against this root's source file, so the
    real signal the check exists for survives -- a byte copy landed by a
    DIFFERENT engine root diverges from these bytes and still reports
    unverified, exactly as a foreign-root trampoline does.

    Derived from the installer's own data, not a hand-list here: the mapping is
    `maximalist`'s own `wrapper_src` source of truth.
    """
    rel = BYTE_COPIED_BIN_SOURCES.get(installed_name)
    if rel is None:
        return False
    try:
        if installed_name == "claude-author":
            # Judged against the registered engine's wrapper, never the agent-klabauter
            # tree when an engine is registered.
            from coordinator_core.install._shared import claude_author_wrapper_source

            source = claude_author_wrapper_source(agent_klabauter_root)
        else:
            source = agent_klabauter_root.joinpath(*rel)
        return source.read_bytes() == path.read_bytes()
    except OSError:
        return False


def _names_the_installer_gives_an_image(expected_names, bin_dir: Path) -> list[str]:
    """The subset of `expected_names` the forwarder writer actually installs a
    native image for -- the only population a currency audit can ask about.

    THE AUDIT USED TO BE HANDED ALL OF THEM, and a name with no image is
    indistinguishable at that layer from a name whose image is a build
    behind, so every deliberately-imageless name reported stale forever. It
    is not a cosmetic miscount: `door_image_stale` fails `complete`, so the
    install's own completeness report went red on a correct install, and a
    red that is always red is a red nobody reads.

    THE FILTER IS THE WRITER'S OWN TWO PREDICATES, not a roster.
    `_write_native_door_forwarder` refuses exactly twice -- a process-
    replacing entrypoint (`name_gets_door_image`) and a name the published
    engine carries no script for (`launcher_is_installable`) -- so asking
    the same two questions here cannot drift from what the writer did. A
    hand-kept list, or the door-eligible allowlist, both misclassify in both
    directions; these two are the writer, quoted.

    THE ENGINE ROOT COMES FROM THE DOOR'S OWN SIDECAR, which is the root the
    installed images were built against -- the right question, and the only
    one answerable from a `bin/` alone. Unreadable sidecar drops only the
    `launcher_is_installable` leg: the warm-servable filter still applies,
    and the remainder audits as before rather than being silently exempted.
    """
    names = [n for n in expected_names if name_gets_door_image(n)]

    try:
        engine_root = Path(
            (bin_dir / door_build.SIDECAR_FILENAME).read_text(encoding="utf-8").strip()
        )
    except OSError:
        return names
    if not str(engine_root):
        return names
    return [n for n in names if launcher_is_installable(engine_root, n)]


def _is_door_owned_forwarder_slot(installed_name: str, path: Path, bin_dir: Path) -> bool:
    """True iff `installed_name`/`path` is the `coordinator-invoke` forwarder
    slot AND the native warm-engine door has legitimately claimed it --
    `coordinator_core.install.door_install.install_door()`'s documented
    behaviour on a successful install (its module docstring's Windows
    paragraph; `door_uninstall.uninstall_door()` is the reverse leg that
    puts a plain forwarder back when the door is removed).

    Still narrower than "does `is_door_installed` say yes anywhere in
    `bin_dir`". `BARE_FORWARDER_NAME` is exempt on the door's presence
    alone; every OTHER name must be one this installer recorded writing an
    image for AND be a native image right now, so a door installed at
    `coordinator-invoke` can never be read as covering a DIFFERENT
    forwarder slot whose body fails `forwarder_body_is_ours` for an
    unrelated reason (a real corruption). On POSIX `BARE_FORWARDER_NAME` and
    `DOOR_INSTALLED_NAME` are the identical bare string, so this is exactly
    the slot the door overwrites; on Windows the door installs at the
    distinct `coordinator-invoke.exe` path and never touches this slot's
    body at all, so `forwarder_body_is_ours` already passes there and this
    function is not reached for a genuinely-installed Windows door.

    `is_door_installed` itself only checks presence of the platform-resolved
    door binary plus its engine-root sidecar at `bin_dir` -- cheap and
    already the load-bearing presence oracle `install_door`/`door_uninstall`
    themselves use, not re-derived here.

    Signature unchanged (C5): this predicate's boolean-only return is a
    pre-existing, wider contract several callers already rely on (see
    `test_report_reads_a_cut_over_bin_correctly.py`). Whether the manifest
    read behind the per-name-image check below was itself measured is
    exposed separately via `_read_native_forwarder_manifest_state` --
    `check_settings_home` queries that directly rather than through this
    function's return value.
    """
    if not is_door_installed(bin_dir):
        return False
    if installed_name == BARE_FORWARDER_NAME:
        return True

    # THE PER-NAME IMAGES (C5), WHICH THIS PREDICATE PRE-DATES. Cutting a
    # name over installs the door under that name, so its body is a
    # compiled image and `forwarder_body_is_ours` -- which looks for the
    # Python forwarder marker -- correctly says no. That is the CORRECT end
    # state, not corruption, and reading it as corruption is not a cosmetic
    # miscount: on this box the report said `2/376 verified` on a healthy
    # install, which is a completeness check nobody can act on and everybody
    # reads past.
    #
    # TWO CONDITIONS, AND NEITHER ALONE. The manifest says THIS INSTALLER
    # wrote an image for this name; the magic bytes say the file sitting
    # there IS one. Manifest alone would exempt a name whose image was later
    # replaced by garbage -- exactly the corruption the `installed_name`
    # gate above was written to keep catching (see this module's own
    # `test_door_owned_check_does_not_cover_unrelated_corrupt_forwarders`).
    # Magic alone would exempt any binary someone dropped into `bin/`.
    manifest_state = _read_native_forwarder_manifest_state(bin_dir)
    return installed_name in manifest_state.names and is_native_image(path)


def _venv_is_the_resolved_interpreter(settings_home_path: Path) -> bool:
    """Does a machine-local interpreter pin resolve INTO the settings-home venv?

    True means this box exercised the break-glass fallback and something now
    depends on the venv, so its absence is a broken pin worth reporting. False
    means nothing points there -- the machine-first state, where the directory
    is correctly absent.

    Reads the registry directly (`machine_resolver.registry_get`, tomllib, no
    subprocess) rather than through the `machine-local` CLI: the CLI lives
    under the resettable `~/.claude/bin/`, and this check runs on install paths
    where that may not exist yet.

    Fail-open on an unreadable registry: a registry we cannot read is not
    evidence that the venv is load-bearing, and guessing "required" there would
    reintroduce the permanent red this predicate exists to remove.
    """
    venv = settings_home_path / _VENV_REL
    for key in _VENV_PIN_KEYS:
        try:
            pin = registry_get(key)
        except Exception:
            return False
        if not pin:
            continue
        try:
            if Path(pin).is_relative_to(venv):
                return True
        except (OSError, ValueError):
            continue
    return False


def _publish_config_applies() -> bool:
    """False on a consumer box: ``install_percolate_identity`` SKIPs there, so demanding the
    file would fail a check re-running setup can never satisfy."""
    try:
        from coordinator_core import machine_profile as _mp

        return _mp.machine_profile() != "consumer"
    except Exception:
        return True


def check_settings_home(
    settings_home_path: Path, agent_klabauter_root: Path, *, is_windows: "bool | None" = None
) -> SettingsHomeReport:
    """Stat the settings home and report what is actually there.

    Mutation-test contract: this must fail when the settings home stops
    being populated, not when the enumeration text drifts -- every check
    below is a live `Path.exists()`/dir-listing read against
    `settings_home_path`, never a read of a self-reported manifest
    (e.g. `bin/.coordinator-bin-manifest.json`, which the installer itself
    writes and would report green even if the installer silently failed to
    land a forwarder). Forwarder bodies are read, not merely stat'd -- see
    `forwarder_body_is_ours`.

    PRESENCE IS NOT CURRENCY, AND THE FORWARDER COUNT ONLY EVER ANSWERED
    PRESENCE. Every check above asks "is a body here, and is it ours" --
    a question an installed door image one build behind passes cleanly,
    because it IS ours, just older. On Windows the `.exe` image is the only
    launcher a name gets (ONE ENTRYPOINT PER PLATFORM), so the count could
    read `384/384 verified` while all 373 installed images predated the fix
    the operator had just installed and `cross-repo-memo` hung on every
    call (2026-09-01). Reporting a green count in that state is worse than
    reporting nothing, because it actively tells the operator the box is
    current. `door_image_stale` closes that: it re-derives each image
    against the committed prebuilt via
    `door_install.audit_installed_image_currency`, and a non-empty list
    fails `complete` on the same terms as a missing forwarder.
    """
    report = SettingsHomeReport(settings_home_path=settings_home_path)

    for label, rel, kind, source, required in _FIXED_MEMBERS:
        p = settings_home_path / rel
        present = p.is_dir() if kind == "dir" else p.is_file()
        if rel == _VENV_REL and not required:
            required = _venv_is_the_resolved_interpreter(settings_home_path)
        if rel == ".percolate-identity" and required:
            required = _publish_config_applies()
        report.members.append(
            SettingsHomeMember(
                label=label,
                path=p,
                kind=kind,
                present=present,
                source=source,
                required=required,
                retired=rel in _RETIRED_MEMBER_RELS,
            )
        )

    resolved_engine_root = resolve_engine_root_for_install()
    report.members.extend(resolver_shim_members(settings_home_path, resolved_engine_root.root))
    report.members.extend(
        static_family_members(settings_home_path, resolved_engine_root.root, is_windows=is_windows)
    )

    try:
        expected = expected_forwarders(agent_klabauter_root)
    except OSError as exc:
        report.forwarder_derivation_error = str(exc)
        return report

    # A name `_derive_agent_helper_target_map` reports is not necessarily a
    # name the installer ever gives a launcher -- `renamed_script` and
    # `launcher_is_installable` are `_write_native_door_forwarder`'s own
    # predicates. Filtering the EXPECTED set by the writer's own predicates,
    # not a hand-list, keeps this in lockstep with the writer the same way
    # `_names_the_installer_gives_an_image` already does for the currency
    # audit below -- see that function's docstring for why a hand-kept list
    # or the door-eligible allowlist both misclassify in both directions.
    # An unresolved engine root drops this filter entirely rather than
    # excluding everything: `resolve_engine_root_for_install` returning no
    # root means the question is unanswerable here, not that nothing
    # qualifies.
    if resolved_engine_root.root is not None:
        windows = os.name == "nt" if is_windows is None else is_windows
        renamed = {
            name: published
            for name in expected
            if (published := renamed_script(resolved_engine_root.root, name))
        }
        excluded = sorted(
            name
            for name in expected
            if (
                windows
                if name in renamed
                else not launcher_is_installable(resolved_engine_root.root, name)
            )
        )
        if excluded:
            report.forwarder_excluded = excluded
        expected = {
            n: renamed.get(n, t) for n, t in expected.items() if n not in excluded
        }

    report.forwarder_expected = len(expected)
    bin_dir = settings_home_path / "bin"

    # NO DOOR IMAGE AT ALL IS NOT AN AUDIT FAILURE. `audit_installed_image_currency`
    # raises unconditionally when `bin_dir` carries no readable
    # `DOOR_INSTALLED_NAME` -- a normal state for a box that has landed only
    # Python forwarders (see `door_install.audit_installed_image_currency`'s
    # own "NO DOOR MEANS NO IMAGES TO AUDIT" paragraph). Reporting THAT as
    # `door_image_audit_error` made `format_report_lines` print an
    # unconditional FAIL line while `complete` stayed True (nothing else in
    # the fixture was broken) -- one module disagreeing with itself about
    # whether the settings home was complete. Gated on the exe's own
    # presence, not `is_door_installed` (which also demands the sidecar):
    # the audit's only real precondition is readable bytes at
    # `DOOR_INSTALLED_NAME`, the same file `_reference_image_bytes` reads.
    if (bin_dir / DOOR_INSTALLED_NAME).is_file():
        try:
            audit = audit_installed_image_currency(
                bin_dir, _names_the_installer_gives_an_image(expected.keys(), bin_dir)
            )
        except DoorInstallError as exc:
            report.door_image_audit_error = str(exc)
            audit = ImageCurrencyAudit(current=[], stale=[])
        else:
            report.door_image_stale = audit.stale
    else:
        audit = ImageCurrencyAudit(current=[], stale=[])
    door_current = set(audit.current)

    missing: list[str] = []
    unverified: list[str] = []
    door_owned: list[str] = []
    byte_copied: list[str] = []
    manifest_unmeasured: list[str] = []
    present_count = 0
    for installed_name, target in sorted(expected.items()):
        # THE IMAGE IS CHECKED BEFORE THE PYTHON BODY, NOT AFTER IT. Under
        # ONE ENTRYPOINT PER PLATFORM a cut-over name has NO Python body --
        # `door_install.remove_superseded_python_forwarders` deletes it on a
        # successful cutover, deliberately. Reading the body first therefore
        # scores a correctly-installed box as 367 missing forwarders, which
        # is what this report did the first time the door leg actually ran
        # (2026-09-01): `17/384 verified` on a box whose every name resolved.
        if installed_name in door_current:
            door_owned.append(installed_name)
            present_count += 1
            continue
        path = bin_dir / installed_name
        if not path.is_file():
            missing.append(installed_name)
            continue
        if forwarder_body_is_ours(path, target):
            present_count += 1
        elif _byte_copied_body_matches_source(installed_name, path, agent_klabauter_root):
            byte_copied.append(installed_name)
            present_count += 1
        else:
            # Only consult manifest measurement when `_is_door_owned_
            # forwarder_slot` itself would -- its two early-return branches
            # (no door installed; the bare-forwarder-name exemption) never
            # read the manifest, so flagging "unmeasured" for them would be
            # noise about a read that predicate never performs.
            if is_door_installed(bin_dir) and installed_name != BARE_FORWARDER_NAME:
                if not _read_native_forwarder_manifest_state(bin_dir).measured:
                    manifest_unmeasured.append(installed_name)
            if _is_door_owned_forwarder_slot(installed_name, path, bin_dir):
                door_owned.append(installed_name)
                present_count += 1
            else:
                unverified.append(installed_name)
    report.forwarder_present = present_count
    report.forwarder_missing = missing
    report.forwarder_unverified = unverified
    report.forwarder_door_owned = door_owned
    report.forwarder_byte_copied = byte_copied
    report.native_forwarder_manifest_unmeasured = manifest_unmeasured
    return report


def format_report_lines(report: SettingsHomeReport) -> list[str]:
    """Human-readable PASS/FAIL lines for the `scripts/setup.py` report step.

    An absent OPTIONAL member renders SKIP, not FAIL -- it is enumerated
    because DoE named the namespace, not demanded because agent-klabauter installs it.
    """
    lines: list[str] = []
    for m in report.members:
        if m.retired:
            if m.present:
                lines.append(
                    f"  RESIDUE [settings-home] {m.label} -> {m.path}: retired directory "
                    "still present; re-run `python3 scripts/setup.py` to remove it"
                )
            else:
                lines.append(f"  PASS [settings-home] {m.label} -> absent")
            continue
        if m.present:
            status = "PASS"
        else:
            status = "FAIL" if m.required else "SKIP"
        line = f"  {status} [settings-home] {m.label} -> {m.path} ({m.source})"
        if not m.present and m.remedy:
            line += f"; remedy: {m.remedy}"
        lines.append(line)

    if report.forwarder_derivation_error is not None:
        lines.append(
            "  FAIL [settings-home] bin/ forwarder set could not be derived from "
            f"coordinator/bin/: {report.forwarder_derivation_error}"
        )
    else:
        forwarders_ok = not report.forwarder_missing and not report.forwarder_unverified
        lines.append(
            f"  {'PASS' if forwarders_ok else 'FAIL'} [settings-home] "
            f"bin/ forwarders: {report.forwarder_present}/{report.forwarder_expected} verified"
        )
        for label, names in (
            ("missing", report.forwarder_missing),
            ("body not this root's", report.forwarder_unverified),
            ("door-owned", report.forwarder_door_owned),
            ("byte-copied (bytes match the engine's wrapper source)", report.forwarder_byte_copied),
            (
                "native-forwarder manifest unmeasured (unreadable/malformed, "
                "NOT 'none installed')",
                report.native_forwarder_manifest_unmeasured,
            ),
        ):
            if not names:
                continue
            preview = ", ".join(names[:10])
            more = "" if len(names) <= 10 else f" (+{len(names) - 10} more)"
            lines.append(f"    {label}: {preview}{more}")

        stale_byte_copies = [n for n in report.forwarder_unverified if n in BYTE_COPIED_BIN_SOURCES]
        if stale_byte_copies:
            lines.append(
                f"    remediation ({', '.join(stale_byte_copies)}): re-run "
                "`python3 scripts/setup.py` -- the claude-author step (Step 3.5b) rewrites "
                + ", ".join(f"<settings-home>/bin/{n}" for n in stale_byte_copies)
                + " to the registered engine's wrapper source "
                "(`install-claude-author-wrapper` writes ~/.local/bin/claude-author, not that file)"
            )

        if report.forwarder_excluded:
            names = report.forwarder_excluded
            preview = ", ".join(names[:10])
            more = "" if len(names) <= 10 else f" (+{len(names) - 10} more)"
            lines.append(
                f"    excluded (installer never gives these a launcher): "
                f"{preview}{more}"
            )

    if report.door_image_audit_error is not None:
        lines.append(
            "  FAIL [settings-home] door image currency unverifiable: "
            f"{report.door_image_audit_error}"
        )
    elif report.door_image_stale:
        names = report.door_image_stale
        preview = ", ".join(names[:10])
        more = "" if len(names) <= 10 else f" (+{len(names) - 10} more)"
        lines.append(
            f"  FAIL [settings-home] door images a build behind: {len(names)} "
            f"of {report.forwarder_expected} -- {preview}{more}"
        )
        lines.append(
            "    remediation: run `python scripts/setup.py` from a box with a "
            "registered published engine root"
        )
    return lines


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="settings-home-report",
    source_module="coordinator_core.install.settings_home_report",
    clauses=(
        ShapedClause(
            discovered_by="ensure_settings_home_on_fresh_box (base param)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<home>/.agent-coordinator-settings",
                reason="creates the settings directory on a box that holds neither name",
            ),
        ),
    ),
)

_CUTOVER_MODULE = "coordinator_core.install.settings_home_cutover"

_REPORTED_STATES = ("unmoved", "both")


@dataclass(frozen=True)
class LegacyHomeReport:
    """The relationship between the legacy and canonical settings directories."""

    state: str
    legacy: Path
    new: Path
    check_command: str
    apply_command: Optional[str]
    parked: tuple[Path, ...] = ()


def _engine_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _cutover_command(verb: str, engine_root: Path) -> str:
    """Runnable from any cwd: the module needs the engine root as cwd, so the command enters it first."""
    if sys.platform == "win32":
        return f'cd /d "{engine_root}" && python -m {_CUTOVER_MODULE} {verb}'
    return f'cd "{engine_root}" && python3 -m {_CUTOVER_MODULE} {verb}'


def _cutover_state(base: Path) -> tuple[str, Path, Path]:
    from coordinator_core.install import settings_home_cutover as cutover

    ctx = cutover.Ctx(base=base, env={}, platform=sys.platform, out=sys.stdout)
    return cutover._state(ctx), ctx.old, ctx.new


def legacy_home_report(
    base: Optional[Path] = None, engine_root: Optional[Path] = None
) -> Optional[LegacyHomeReport]:
    """Report an unmoved legacy directory or a migrated compatibility link.

    Read-only: the cutover tool's own state read (two directory scans, no spawn). Moves nothing.
    """
    from coordinator_core._settings_home import _is_link, home_dir

    state, legacy, new = _cutover_state(base if base is not None else home_dir())
    parked = ()
    if _is_link(legacy) and new.is_dir() and legacy.is_dir() and legacy.samefile(new):
        state = "migrated"
        parked = tuple(sorted(path for path in legacy.parent.glob(f"{legacy.name}.retired-*")
                              if path.is_dir() and not _is_link(path)))
    elif state not in _REPORTED_STATES:
        return None
    root = engine_root if engine_root is not None else _engine_root()
    return LegacyHomeReport(
        state=state,
        legacy=legacy,
        new=new,
        check_command=_cutover_command("check", root),
        apply_command=_cutover_command("apply", root) if state == "unmoved" else None,
        parked=parked,
    )


def format_legacy_home_lines(report: LegacyHomeReport) -> list[str]:
    """Report lines for setup and doctor; the same text in both."""
    if report.state == "migrated":
        return [
            f"Settings home migrated to {report.new}; {report.legacy} is a compatibility link.",
            *(f"Legacy settings parked at {path}." for path in report.parked),
        ]
    if report.state == "unmoved":
        return [
            f"settings home not moved: {report.legacy} holds the settings and {report.new} does not exist. "
            "Nothing was moved.",
            f"  check (read-only): {report.check_command}",
            f"  move (inside this box's pause, after check): {report.apply_command}",
        ]
    return [
        f"legacy settings home {report.legacy} still holds content beside {report.new}. Nothing was moved.",
        f"  list it (read-only): {report.check_command}",
    ]


def ensure_settings_home_on_fresh_box(base: Optional[Path] = None) -> Optional[Path]:
    """Create the settings directory when `base` holds neither name; return it, else None.

    A box holding either directory is left alone (the legacy one moves through settings_home_cutover). Skipped while
    COORDINATOR_SETTINGS_HOME names the home: an override creates nothing beside it.
    """
    from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME, home_dir

    if os.environ.get("COORDINATOR_SETTINGS_HOME"):
        return None
    root = base if base is not None else home_dir()
    target = root / SETTINGS_DIR_NAME
    if target.exists() or (root / LEGACY_SETTINGS_DIR_NAME).exists():
        return None
    target.mkdir(parents=True, exist_ok=True)
    return target


def journal_fresh_box(created: Optional[Path]) -> None:
    """Journal `ensure_settings_home_on_fresh_box`'s result for the install receipt."""
    from coordinator_core.install import resolution_journal

    entries = [] if created is None else [WriteSurfaceEntry(kind="file-path", path=str(created))]
    resolution_journal.record_resolution(WRITE_SURFACE.writer_id, 0, entries)
