"""
coordinator_core.root_channel_reconcile -- reconcile the channels that each
answer "where is root X?", and report where they disagree.

THE DEFECT SHAPE, three times in one day:

  1. 2026-08-22, install dogfood on `machine-b`. The pointer file
     `<settings-home>/machine-local/.agent-klabauter-root` held a
     drive-lettered Windows path for the published mirror -- on a Mac,
     arrived through a git-synced `~/.claude` meta-repo. The registry key
     `repos.agent_klabauter` held that box's correct POSIX path the whole
     time. The two channels
     disagreed SILENTLY: `cc_invoke`'s rung 1.5
     (`coordinator/bin/lib/engine_bootstrap.py :: _resolve_engine_root`)
     reads the pointer, finds no stamp under a path that does not exist,
     and falls through to a lower rung that resolves the live tree -- so
     every live op from settings-home `bin/` failed with a message about
     an unstamped clone, naming no path and no pointer file.

  2. 2026-08-22, independently. DoE's `_engine_root.resolve_agent_klabauter_root`
     answers `repos.agent_klabauter` (classed `resolved-engine`) while
     agent-klabauter's `trusted_root_guard._agent_klabauter_root` answers
     `repos.agent_klabauter` and never reads that key at all -- one ladder
     hands out a root the other refuses, and an operator was handed an
     unrunnable remediation path out of it.
     Filed: `state/bug-backlog/2026-08-22-published-mirror-resolves-as-
     agent-klabauter-live-root-but-is-never-trusted.yaml`.

  3. 2026-08-22, same day again. `require_dispatch_engine_on_path()`
     resolves the published mirror, so a script running FROM the live tree
     imports `coordinator_core` from the mirror instead -- measured against
     `coordinator/scripts/chain-walk.py --preflight`, which kept reporting
     its `coordinator-claude` dependency `[FAIL]` after the fix for it had
     landed in the live tree and its unit tests passed. The tree and the
     mirror are two channels for "which code is running", and nothing said
     they had diverged.

All three are the same defect: N channels answer one question, a resolver
picks one by precedence, and the disagreement is never surfaced. Precedence
is correct and is NOT what this module changes -- resolvers keep their
ladders. What was missing is a reader that looks at every channel at once and
says which ones disagree, and which name a path that is not there.

GENERAL, NOT PER-FILENAME (this module's reason to exist): the fix asked for
after incident 1 was "detect a pointer file that disagrees with its registry
key". Written for `.agent-klabauter-root` alone it would have seen neither
of the other two. `_ROOTS` is therefore a table of logical roots, each with
the full set of channels that claim to answer for it; adding a root or a
channel is a row, not a code path.

WHAT THIS DOES AND DOES NOT REACH. Incidents 1 and 2 are both channels
holding a PATH, and this module reconciles them directly. Incident 3 is one
rung further out -- the divergence is between two trees' CONTENTS, not two
recorded paths -- so what lands here for it is the `agent_klabauter` row
proving the mirror path every importer resolves to. Closing incident 3
properly needs a content/stamp comparison between the live tree and the
mirror it publishes to, which belongs with `publish_lag` (already the
publish-staleness reader) rather than here; the backlog row filed alongside
this module carries that.

Negative-spec:
  - Does NOT resolve a root for any caller and does NOT change any ladder's
    precedence. `engine_root`, `engine_bootstrap`, and `trusted_root_guard`
    keep their own orderings; this module only reports on them.
  - Does NOT write, repair, or normalise any channel. A disagreement is an
    operator decision (which of two paths is the real one), never something
    to guess at -- and one of the channels here lives in an operator's
    git-synced meta-repo, shared across machines.
  - Does NOT spawn a subprocess and does NOT import `coordinator_core.ops`
    (the same bound `engine_root_census` documents: this is reachable from
    diagnostics on the dispatch path, and an `ops` import there costs an
    eager walk of ~206 op modules).
  - Never raises out of `reconcile()` / `reconcile_all()`: an unreadable
    channel is reported as unreadable, which is itself the finding.
"""

from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Tuple

__all__ = [
    "Channel",
    "RootReconciliation",
    "reconcile",
    "reconcile_all",
    "disagreement_message",
    "remedy_lines",
]


@dataclass(frozen=True)
class _ChannelSpec:
    """One place a root's path can be written down. `kind` is either
    `"registry"` (a dotted machine-local registry key) or `"pointer"` (a
    machine-local pointer file's basename)."""

    kind: str
    locator: str


@dataclass(frozen=True)
class _RootSpec:
    name: str
    purpose: str
    channels: Tuple[_ChannelSpec, ...]


#: The logical roots this box writes down more than once, and every channel
#: that claims to answer for each. Rows, not code paths -- see the module
#: docstring's "GENERAL, NOT PER-FILENAME".
_ROOTS: Tuple[_RootSpec, ...] = (
    _RootSpec(
        name="agent_klabauter",
        purpose="the published engine build every warm dispatch resolves to (DR-326)",
        channels=(
            _ChannelSpec("registry", "repos.agent_klabauter"),
            # publishing writes here; dispatch resolves the key above
            _ChannelSpec("registry", "publish.mirrors.agent_klabauter.path"),
            _ChannelSpec("pointer", ".agent-klabauter-root"),
        ),
    ),
    _RootSpec(
        name="agent_klabauter",
        purpose="the live agent-klabauter working tree (source, never a dispatch target)",
        channels=(
            _ChannelSpec("registry", "repos.agent_klabauter"),
            _ChannelSpec("registry", "engine.working_repos.agent_klabauter"),
        ),
    ),
)


@dataclass(frozen=True)
class Channel:
    """One channel's answer for one root.

    `value` is the raw text the channel held, `None` when the channel is
    silent (key absent, pointer file absent) and the empty string never
    appears -- an empty registry value is "not found" by
    `machine_resolver.registry_get`'s own contract and an empty pointer file
    is treated the same way here.

    `origin` names the exact key or file path the value came from, so a
    reader is sent to the thing they have to edit rather than to a concept.
    `unreadable` distinguishes "this channel said nothing" from "this
    channel could not be read", which are different operator problems.
    """

    name: str
    origin: str
    value: Optional[str]
    exists: bool
    unreadable: bool = False


@dataclass(frozen=True)
class RootReconciliation:
    """Every channel's answer for one root, plus what is wrong with the set."""

    root: str
    purpose: str
    channels: Tuple[Channel, ...]
    #: Channel names whose values are not the same path, when two or more
    #: channels spoke. Empty when the speaking channels agree.
    disagreeing: Tuple[str, ...]
    #: Channels naming a missing directory, plus missing pointers for a
    #: configured root. Unconfigured roots remain silent.
    absent_targets: Tuple[str, ...]
    #: Pointer channels that are silent while the row's registry key (its
    #: first channel) is set. A pointer is read before any registry rung, so
    #: its absence sends resolvers down a lower rung; "only the registry
    #: spoke" is a gap, not agreement.
    missing_pointers: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.disagreeing and not self.absent_targets and not self.missing_pointers


def _normalise(raw: str) -> str:
    """Compare-form for a channel value: whitespace-stripped, trailing
    separators removed, `os.path.normpath`'d.

    Deliberately NOT `Path.resolve()`. A channel value naming a path that
    does not exist here is the case this module was built for, and
    `resolve()` on a foreign-platform path (a drive-lettered one on a Mac)
    silently anchors it to the current working directory -- turning the
    finding into a plausible-looking absolute path that differs per caller.
    """
    text = raw.strip().rstrip("/\\")
    if not text:
        return ""
    return os.path.normpath(text)


def _read_pointer(machine_local: Path, basename: str) -> Tuple[Optional[str], bool]:
    """Return `(value, unreadable)` for a machine-local pointer file."""
    path = machine_local / basename
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None, False
    except (OSError, UnicodeDecodeError):
        return None, True
    return (text or None), False


def _read_registry(key: str) -> Tuple[Optional[str], bool]:
    """Return `(value, unreadable)` for a dotted machine-local registry key."""
    try:
        from coordinator_core.machine_resolver import registry_get

        value = registry_get(key)
    except Exception:
        return None, True
    if value is None:
        return None, False
    value = value.strip()
    return (value or None), False


def _channel_for(spec: _ChannelSpec, machine_local: Path) -> Channel:
    if spec.kind == "pointer":
        origin = str(machine_local / spec.locator)
        value, unreadable = _read_pointer(machine_local, spec.locator)
        name = f"pointer {spec.locator}"
    else:
        origin = spec.locator
        value, unreadable = _read_registry(spec.locator)
        name = f"registry {spec.locator}"
    exists = False
    if value:
        try:
            exists = Path(value).is_dir()
        except OSError:
            exists = False
    return Channel(name=name, origin=origin, value=value, exists=exists, unreadable=unreadable)


def reconcile(root_name: str, machine_local: Optional[Path] = None) -> RootReconciliation:
    """Reconcile every channel for one named root in `_ROOTS`.

    `machine_local` overrides where pointer files are read from; it exists
    for tests and for a caller that already resolved settings-home, not as a
    second resolver -- the default comes from
    `coordinator_core._settings_home.machine_local_dir()`.

    Raises `KeyError` for a name not in `_ROOTS`. That is a caller bug (a
    typo'd row name), not a box condition, and is the one thing here that is
    allowed to raise.
    """
    spec = next((r for r in _ROOTS if r.name == root_name), None)
    if spec is None:
        raise KeyError(root_name)

    if machine_local is None:
        from coordinator_core._settings_home import machine_local_dir

        machine_local = machine_local_dir()

    channels = tuple(_channel_for(c, Path(machine_local)) for c in spec.channels)

    speaking = [c for c in channels if c.value]
    forms = {_normalise(c.value or "") for c in speaking}
    disagreeing: Tuple[str, ...] = ()
    if len(forms) > 1:
        disagreeing = tuple(c.name for c in speaking)

    absent = tuple(
        c.name for c in channels
        if (c.value and not c.exists)
        or (speaking and c.name.startswith("pointer ") and c.value is None)
    )

    missing: Tuple[str, ...] = ()
    if channels and channels[0].value:
        missing = tuple(
            c.name
            for c, cs in zip(channels, spec.channels)
            if cs.kind == "pointer" and c.value is None and not c.unreadable
        )

    return RootReconciliation(
        root=spec.name,
        purpose=spec.purpose,
        channels=channels,
        disagreeing=disagreeing,
        absent_targets=absent,
        missing_pointers=missing,
    )


def reconcile_all(machine_local: Optional[Path] = None) -> Tuple[RootReconciliation, ...]:
    """Reconcile every root in `_ROOTS`."""
    return tuple(reconcile(spec.name, machine_local) for spec in _ROOTS)


def _flagged(report: RootReconciliation) -> list[Channel]:
    return [
        c
        for c in report.channels
        if c.name in report.disagreeing or c.name in report.absent_targets
    ]


def _remedy_for(channel: Channel, good_path: str) -> str:
    """The runnable command that rewrites one flagged channel to `good_path`."""
    from coordinator_core._settings_home import settings_home

    def quote(value: str) -> str:
        if os.name == "nt":
            return "'" + value.replace("'", "''") + "'"
        return shlex.quote(value)

    python = ("& " if os.name == "nt" else "") + quote(sys.executable)
    if channel.name.startswith("pointer "):
        code = (
            "from pathlib import Path; import sys; p = Path(sys.argv[1]); "
            "p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_text(sys.argv[2], encoding='utf-8')"
        )
        return f"{python} -c {quote(code)} {quote(channel.origin)} {quote(good_path)}"
    script = settings_home() / "bin" / "machine-local"
    return f"{python} {quote(str(script))} set {quote(channel.origin)} {quote(good_path)}"


def remedy_lines(reports: Sequence[RootReconciliation]) -> list[str]:
    """One runnable remedy per disagreeing or absent channel, in report order.

    A unique existing directory supplies the target. When existing channels
    disagree, or none exists, the operator must choose `<real-root>`.
    """
    out: list[str] = []
    for report in reports:
        if report.ok:
            continue
        existing = {_normalise(c.value): c.value for c in report.channels if c.value and c.exists}
        good = next(iter(existing.values())) if len(existing) == 1 else None
        for channel in _flagged(report):
            lead = "" if good else "(replace <real-root> with the real checkout path) "
            out.append(
                f"  {report.root}: {channel.origin}: "
                f"{lead}{_remedy_for(channel, good or '<real-root>')}"
            )
    return out


def disagreement_message(reports: Sequence[RootReconciliation]) -> Optional[str]:
    """One operator-facing block naming every disagreeing or absent channel
    with its runnable remedy, or `None` when every root reconciles.

    Guard-messaging register (`docs/wiki/guard-messaging.md` § Register):
    one fact per line, each line naming the exact key or file to edit, and a
    single terse alternative at the end. No decision-record citation --
    channels disagreeing is a data condition, and citing a ruling for it
    sends the reader to a decision record instead of to their pointer file.
    """
    lines: list[str] = []
    for report in reports:
        if report.ok:
            continue
        for channel in report.channels:
            if channel.name in report.missing_pointers:
                lines.append(
                    f"  {report.root}: {channel.origin} is missing while "
                    f"{report.channels[0].origin} = {report.channels[0].value!r}"
                )
            if channel.name in report.disagreeing or channel.name in report.absent_targets:
                state = "path does not exist" if not channel.exists else "disagrees"
                lines.append(
                    f"  {report.root}: {channel.origin} = {channel.value!r} ({state})"
                )
    if not lines:
        return None
    return (
        "root-resolution channels disagree; each line is a place the root is "
        "written down:\n"
        + "\n".join(lines)
        + "\nRemedy, per channel (run the one for the channel that is wrong):\n"
        + "\n".join(remedy_lines(reports))
        + "\nResolvers read channels in their own precedence order and will not "
        "reconcile this for you."
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI: `python3 -m coordinator_core.root_channel_reconcile`.

    Exit 0 when every root reconciles, 1 when any channel disagrees or names
    an absent path. Runnable before any Claude Code session exists -- this is
    the remediation `warm.client` and `skew` name on the cold path, where a
    slash command cannot run (`coordinator/tests/
    test_cold_path_remediation_is_runnable.py`).
    """
    import argparse

    parser = argparse.ArgumentParser(prog="root_channel_reconcile")
    parser.add_argument(
        "--machine-local",
        default=None,
        help="machine-local directory to read pointer files from (default: resolved settings-home)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    reports = reconcile_all(Path(args.machine_local) if args.machine_local else None)
    for report in reports:
        print(f"{report.root} -- {report.purpose}")
        for channel in report.channels:
            if channel.unreadable:
                shown = "<unreadable>"
            elif channel.value is None:
                shown = "<silent>"
            else:
                shown = f"{channel.value} ({'exists' if channel.exists else 'ABSENT'})"
            print(f"  {channel.name}: {shown}")

    message = disagreement_message(reports)
    if message is None:
        print("all root-resolution channels agree")
        return 0
    print(message)
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
