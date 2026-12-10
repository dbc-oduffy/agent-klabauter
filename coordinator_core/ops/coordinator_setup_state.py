"""
coordinator_core.ops.coordinator_setup_state — setup/orientation milestone
receipt reader/writer at ~/.claude/coordinator-setup-state.yaml.

Purpose: durable, per-machine evidence that coordinator setup concluded and
(optionally) that the operator started/completed the guided orientation. This
is a RECEIPT in the sense of coordinator-content-repo coordinator/docs/wiki/install-playbook-rationale/plugin-identity-and-health-sentinels.md
— written by the actor whose action it witnesses, stale = signal not lie. It
is the cross-repo chaining contract: sibling (branch/leaf) repos read it to
confirm coordinator is bootstrapped before chaining their own
setup/orientation after it.

Idempotent and enduring: each milestone timestamp is set ONCE (first
occurrence wins) and never overwritten on re-run, so re-running /setup or
re-taking the tour does not rewrite history.

Spec backlink: coordinator-content-repo coordinator/docs/wiki/install-playbook-rationale/coordinator-setup-state-receipt.md (coordinator-content-repo)
Port of: coordinator-setup-state.sh (DoE b5a4192c, 2026-07-20)
Spec backlink: coordinator-content-repo:pln-bash-polyglot-clean-slate-full-5c71ee

Commands:
    record <milestone>   set <milestone>_at if unset (atomic, first-write-wins);
                          orientation_* only -- setup_concluded is a no-op
    check  <milestone>   exit 0 if recorded, 1 if not
    status                print the receipt (or note absence)
    withheld              print the withheld-run record as JSON; exit 1 if none
    auto-record-if-source-is-live
                          retired no-op: exits 0, writes nothing -- except on a
                          doubled CLAUDE_HOME (see Environment below), which
                          is reported and exits 2 on every subcommand.

    milestone in { setup_concluded, orientation_started, orientation_completed }

`record setup_concluded` is a retired no-op too. `setup_concluded_at` and the
`setup_receipt` block are written only by `record_setup_concluded(SetupReceipt)`,
called by the installer at the end of a completed run.

Environment: CLAUDE_CONFIG_DIR, when set, is the directory holding the receipt
(it outranks CLAUDE_HOME and $HOME, so a sandbox build never touches
`$HOME/.claude`). Otherwise CLAUDE_HOME (defaults to $HOME) selects the install root. It names
the PARENT of `.claude`, never `.claude` itself — every resolver below appends
that segment. `CLAUDE_HOME=$HOME/.claude` therefore resolves the receipt to
`$HOME/.claude/.claude/coordinator-setup-state.yaml`; that is rejected outright
(`_settings_home.reject_doubled_claude_home`) rather than silently written,
because on a box whose doubled directory already exists the write succeeds, the
receipt splits, and every gating reader of the canonical file reports PENDING
forever.

Negative-spec (faithfully reproduced bash-oracle quirks, NOT bugs to fix here):
    - `record` does NOT create missing intermediate directories under
      CLAUDE_HOME — if `<CLAUDE_HOME>/.claude` (the resolved state-file parent)
      does not exist, the bash oracle's `mktemp` call fails and the script
      exits 1 with a "mktemp failed (seed)" diagnostic. This port reproduces
      that failure mode exactly (raises via os.makedirs=False semantics: no
      makedirs call at all) rather than silently creating the directory —
      changing this would change first-run behavior on a machine whose
      ~/.claude doesn't exist yet, which is exactly the population this
      milestone-receipt is meant to observe.
    - Locking (bash used a portable `mkdir`-based advisory lock, best-effort,
      ~5s timeout) is NOT reproduced here — this port trades the bash
      lock-file dance for a single-process atomic temp-file + os.replace,
      which is safe for this port's own writes but does not exclude a
      concurrent SEPARATE process (bash-era or otherwise) also racing this
      same state file. Acceptable: this receipt is idempotent/first-write-wins
      by design (worst case under a race is a benign slightly-later
      timestamp), matching the bash oracle's own "best-effort" framing of its
      lock.
    - `status` treats a seeded-but-empty (header-only) file as NOT concluded
      (exit 1) — a crash between seed and first record must not be mistaken
      for a completed setup by a gating reader.
"""

from __future__ import annotations

# Generator-provenance declaration: cmd_record()/_seed_file_if_absent()
# write only to <CLAUDE_HOME>/.claude/coordinator-setup-state.yaml -- the
# operator's home directory, outside agent-klabauter's own tracked tree entirely.
GENERATES = []

import json

import yaml
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from coordinator_core._settings_home import reject_doubled_claude_home
from coordinator_core.install.write_surface import (
    StaticClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.session.declared_writes import declare_write

_MILESTONES = ("setup_concluded", "orientation_started", "orientation_completed")

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="coordinator-setup-state",
    source_module="coordinator_core.ops.coordinator_setup_state",
    clauses=(
        StaticClause(
            entries=tuple(
                WriteSurfaceEntry(
                    kind="structured-file-key",
                    key=f"{milestone}_at",
                    path="<CLAUDE_CONFIG_DIR>/coordinator-setup-state.yaml",
                    reason=(
                        "cmd_record() merges this one `<milestone>_at` key into "
                        "the receipt YAML via _atomic_write(), preserving every "
                        "other key already present (first-write-wins, never a "
                        "whole-file overwrite of unrelated content) -- the "
                        "structured-file-key shape, not file-path."
                    ),
                )
                for milestone in _MILESTONES
            )
            + (
                WriteSurfaceEntry(
                    kind="structured-file-key",
                    key="setup_receipt",
                    path="<CLAUDE_CONFIG_DIR>/coordinator-setup-state.yaml",
                    reason=(
                        "record_setup_concluded() appends this block with "
                        "`setup_concluded_at` in the same _atomic_write()."
                    ),
                ),
                WriteSurfaceEntry(
                    kind="structured-file-key",
                    key="setup_withheld",
                    path="<CLAUDE_CONFIG_DIR>/coordinator-setup-state.yaml",
                    reason=(
                        "record_setup_withheld() replaces this block in one "
                        "_atomic_write(); record_setup_concluded() drops it."
                    ),
                ),
            ),
        ),
    ),
)
"""This writer's declared write surface — one `structured-file-key` entry
per milestone, derived FROM `_MILESTONES` (never a restated literal list),
so a future edit to `_MILESTONES` alone cannot make this declaration
under- or over-report without its test going red. `kind="structured-file-key"`
rather than `"file-path"`: `_seed_file_if_absent`/`cmd_record` merge one key
into an existing YAML receipt other milestones' keys already live in,
rather than owning the whole file's content as an opaque blob. See spec
backlink: docs/plans/2026-08-06-writer-declared-write-surface-manifest.md,
chunk C3g."""

_USAGE = """Usage:
  coordinator-setup-state.py record <milestone>
  coordinator-setup-state.py check  <milestone>
  coordinator-setup-state.py status
  coordinator-setup-state.py withheld    # print the withheld-run record; exit 1 if none

  milestone ∈ { setup_concluded | orientation_started | orientation_completed }
"""

_SEED_HEADER = """# ~/.claude/coordinator-setup-state.yaml — coordinator setup/orientation receipt.
# Operator-local, per-machine, gitignored, NEVER a publish target.
#
# Cross-repo contract: sibling (branch/leaf) repos read this file to confirm coordinator
# setup concluded before chaining their own setup/orientation after it. The presence of
# a non-empty `setup_concluded_at` is the chaining gate.
#
# Schema + reader idiom: docs/wiki/coordinator-setup-state-receipt.md
# Each *_at timestamp is set once (first occurrence wins) and never overwritten.
version: 1
"""

_KEY_RECORDED_RE_TMPL = r"^{key}:[ \t]+[^ \t#][^\n]*$"


def _is_milestone(value: str) -> bool:
    return value in _MILESTONES


def _home_dir(env: Optional[dict] = None) -> str:
    """The operator's home directory: HOME, then USERPROFILE, then
    `os.path.expanduser("~")`.

    HOME alone is a POSIX assumption. Native Windows (PowerShell, cmd) sets
    USERPROFILE and not HOME, so `env.get("HOME", "")` returned "" and every
    caller below built a RELATIVE path — `.claude/coordinator-setup-state.yaml`
    resolved against the process CWD. `record` then wrote a real receipt into
    whatever repo the operator happened to be standing in, reported that path
    truthfully, and left the actual `~/.claude` receipt untouched. Sibling repos
    gate their own setup chaining on that file, so the miss is silent and
    cross-repo. Never reintroduce a bare HOME lookup here.
    """
    env = env if env is not None else os.environ
    return env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~")


def _claude_home_base(env: Optional[dict] = None) -> str:
    """The `$HOME` analog every path below hangs off: CLAUDE_HOME, else the
    home directory. Rejects a CLAUDE_HOME that already ends in `.claude` — see
    the module docstring's Environment note and
    `_settings_home.reject_doubled_claude_home` for why that is a hard failure
    rather than a warning."""
    env = env if env is not None else os.environ
    override = env.get("CLAUDE_HOME")
    if override:
        reject_doubled_claude_home("CLAUDE_HOME", override)
        return override
    return _home_dir(env)


def _claude_home(env: Optional[dict] = None) -> str:
    """The harness config directory holding the receipt: CLAUDE_CONFIG_DIR when
    set (the same first rung as the installer's `claude_dir()`), else
    `<CLAUDE_HOME or home>/.claude`."""
    env = env if env is not None else os.environ
    override = env.get("CLAUDE_CONFIG_DIR")
    if override:
        return override
    return os.path.join(_claude_home_base(env), ".claude")


def _state_file(env: Optional[dict] = None) -> str:
    return os.path.join(_claude_home(env), "coordinator-setup-state.yaml")


def _key_recorded(key: str, state_file: str) -> bool:
    if not re.match(r"^[a-z_]+$", key):
        return False
    if not os.path.isfile(state_file):
        return False
    pattern = re.compile(_KEY_RECORDED_RE_TMPL.format(key=re.escape(key)), re.MULTILINE)
    try:
        with open(state_file, encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        print(f"skip: _key_recorded: with open(state_file, encoding=\"utf-8\") as fh: failed: {sys.exc_info()[1]}", file=sys.stderr)
        return False
    return bool(pattern.search(content))


def _atomic_write(target: str, content: str) -> None:
    parent = os.path.dirname(target)
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(target) + ".", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_path, target)
        # DR-276: declared AFTER the write lands, never before — the contract
        # is a report of what was ACTUALLY written, not of an intended
        # surface. This is the one real write site both `_seed_file_if_absent`
        # and `cmd_record` funnel through.
        declare_write(target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            print(f"skip: _atomic_write: os.unlink(tmp_path) failed: {sys.exc_info()[1]}", file=sys.stderr)
            pass
        raise


def _seed_file_if_absent(state_file: str) -> None:
    if os.path.isfile(state_file):
        return
    _atomic_write(state_file, _SEED_HEADER)


@dataclass(frozen=True)
class SetupReceipt:
    """What a completed install run did; `phases_skipped` holds elective skips only."""

    phases_ran: Tuple[str, ...]
    phases_skipped: Tuple[Tuple[str, str], ...]
    coordinator_version: Optional[str]
    engine_ref: Optional[str]


def _receipt_block(receipt: SetupReceipt) -> str:
    skipped = [{"id": p, "reason": r} for p, r in receipt.phases_skipped]
    return (
        "setup_receipt:\n"
        f"  phases_ran: {json.dumps(list(receipt.phases_ran))}\n"
        f"  phases_skipped: {json.dumps(skipped)}\n"
        f"  coordinator_version: {json.dumps(receipt.coordinator_version)}\n"
        f"  engine_ref: {json.dumps(receipt.engine_ref)}\n"
    )


_WITHHELD_BLOCK_RE = re.compile(r"^setup_withheld:[ \t]*\n(?:[ \t]+[^\n]*\n?)*", re.MULTILINE)


def _withheld_block(reason: str, blocking_steps: Tuple[str, ...], now: str) -> str:
    # `at` is nested, never a top-level `*_at` key: status and gating readers
    # treat any top-level `<x>_at:` line as a concluded milestone.
    return (
        "setup_withheld:\n"
        f"  at: {json.dumps(now)}\n"
        f"  reason: {json.dumps(reason)}\n"
        f"  blocking_steps: {json.dumps(list(blocking_steps))}\n"
    )


def record_setup_withheld(
    reason: str, blocking_steps: Tuple[str, ...] = (), env: Optional[dict] = None
) -> int:
    """Record that a run ended without concluding setup, replacing any earlier record.

    Never writes `setup_concluded_at`, so the chaining gate stays closed. Returns 1 on
    OSError, never raises it.
    """
    state_file = _state_file(env)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if os.path.isfile(state_file):
            with open(state_file, encoding="utf-8") as fh:
                content = fh.read()
        else:
            content = _SEED_HEADER
        content = _WITHHELD_BLOCK_RE.sub("", content)
        if content and not content.endswith("\n"):
            content += "\n"
        _atomic_write(state_file, content + _withheld_block(reason, tuple(blocking_steps), now))
    except OSError as exc:
        sys.stderr.write(f"coordinator-setup-state: mktemp failed (withheld): {exc}\n")
        return 1
    print(f"Recorded setup_withheld: {now} in {state_file}")
    return 0


def read_setup_withheld(env: Optional[dict] = None) -> Optional[dict]:
    """The withheld-run record as `{at, reason, blocking_steps}`, or None when absent."""
    state_file = _state_file(env)
    if not os.path.isfile(state_file):
        return None
    try:
        with open(state_file, encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return None
    match = _WITHHELD_BLOCK_RE.search(content)
    if not match:
        return None
    record: dict = {}
    for line in match.group(0).splitlines()[1:]:
        key, _, raw = line.strip().partition(":")
        try:
            record[key] = json.loads(raw.strip())
        except ValueError:
            record[key] = raw.strip()
    return record


def cmd_withheld(env: Optional[dict] = None) -> int:
    record = read_setup_withheld(env)
    if record is None:
        print("No withheld-run record.")
        return 1
    print(json.dumps(record))
    return 0


def _read_outcome(state_file: str):
    try:
        with open(state_file, encoding="utf-8", newline="") as fh:
            content = fh.read()
    except FileNotFoundError:
        content = ""
    root = yaml.compose(content, Loader=yaml.SafeLoader)
    data = yaml.safe_load(content)
    if root is None or (isinstance(root, yaml.ScalarNode) and root.value == ""
                        and root.tag == "tag:yaml.org,2002:null"):
        return content, {}, None
    if not isinstance(root, yaml.MappingNode) or not isinstance(data, dict):
        raise ValueError("state must be a YAML mapping")
    keys = [key.value for key, _ in root.value]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate state keys")
    for key in ("setup_receipt", "setup_withheld"):
        if key in data and not isinstance(data[key], dict):
            raise ValueError(f"{key} must be a mapping")
        if key in data:
            json.dumps(data[key], default=_json_scalar, allow_nan=False)
    blockers = data.get("setup_withheld", {}).get("blocking_steps", [])
    if not isinstance(blockers, list) or any(not isinstance(step, str) for step in blockers):
        raise ValueError("blocking_steps must be a list of strings")
    return content, data, root


def _json_scalar(value):
    if isinstance(value, datetime):
        return value.isoformat()
    from datetime import date
    if isinstance(value, date):
        return value.isoformat()
    raise ValueError("receipt contains a non-JSON scalar")


class _OutcomeSpanLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        # Composed aliases normally reuse the anchor's marks, not their own span.
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            from copy import copy
            node = copy(self.anchors[event.anchor])
            node.start_mark, node.end_mark = event.start_mark, event.end_mark
            return node
        return super().compose_node(parent, index)


def _merge_outcome(content: str, root, updates: dict) -> str:
    tokens = list(yaml.scan(content, Loader=yaml.SafeLoader))
    resolved = {}
    def collect(node):
        if id(node) in resolved:
            return
        resolved[id(node)] = node
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                collect(key)
                collect(value)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                collect(value)
    if root is not None:
        collect(root)
    nodes_by_start = {n.start_mark.index: n for n in resolved.values()}
    anchors = {event.anchor: nodes_by_start[event.start_mark.index]
               for event in yaml.parse(content)
               if getattr(event, "anchor", None) and not isinstance(event, yaml.AliasEvent)}
    root = yaml.compose(content, Loader=_OutcomeSpanLoader)
    if not isinstance(root, yaml.MappingNode):
        root = None
    flow = root is not None and root.flow_style
    newline = "\r\n" if "\r\n" in content else "\n"
    pending = dict(updates)
    edits = []
    for key, value in root.value if root else ():
        if key.value not in pending:
            continue
        replacement = pending.pop(key.value)
        start = key.start_mark.index
        owned = [t for t in tokens if start <= t.start_mark.index < value.end_mark.index
                 and t.end_mark.index <= value.end_mark.index
                 and t.end_mark.index > t.start_mark.index]
        end = max([key.end_mark.index, value.end_mark.index
                   if isinstance(value, yaml.ScalarNode) else start] +
                  [t.end_mark.index for t in owned])
        if flow and not replacement:
            following = next((t for t in tokens if t.start_mark.index >= end
                              and isinstance(t, (yaml.FlowEntryToken, yaml.FlowMappingEndToken))), None)
            if isinstance(following, yaml.FlowEntryToken):
                end = following.end_mark.index
            else:
                preceding = [t for t in tokens if t.end_mark.index <= start
                             and isinstance(t, yaml.FlowEntryToken)]
                if preceding:
                    start = preceding[-1].start_mark.index
            owned = [t for t in tokens if start <= t.start_mark.index < end
                     and t.end_mark.index <= end
                     and t.end_mark.index > t.start_mark.index]
        # Scanner tokens cover quoted/block scalars, including literal '#' bytes.
        comments = []
        cursor = start
        for token in owned:
            gap = content[cursor:token.start_mark.index]
            for line in gap.splitlines(keepends=True):
                if "#" in line:
                    comments.append(line if not line.split("#", 1)[0].strip()
                                    else line[line.index("#"):])
            cursor = max(cursor, token.end_mark.index)
        preserved = "".join(comments)
        if preserved and not preserved.endswith(("\n", "\r")):
            preserved += newline
        rendered = replacement.replace("\n", newline).rstrip("\r\n") if replacement else ""
        if flow and replacement:
            rendered = json.dumps(yaml.safe_load(replacement), default=_json_scalar)[1:-1]
        edits.append((start, end, preserved + rendered))
    removed = {t.value for t in tokens if isinstance(t, yaml.AnchorToken)
               and any(start <= t.start_mark.index < end for start, end, _ in edits)}
    for token in tokens:
        if (isinstance(token, yaml.AliasToken) and token.value in removed
                and not any(start <= token.start_mark.index < end for start, end, _ in edits)):
            value = yaml.safe_load(yaml.serialize(anchors[token.value]))
            rendered = yaml.safe_dump(value, default_flow_style=True).rstrip("\n")
            if rendered.endswith("\n..."):
                rendered = rendered[:-4]
            edits.append((token.start_mark.index, token.end_mark.index,
                          rendered.replace("\n", newline)))
    for start, end, replacement in sorted(edits, reverse=True):
        content = content[:start] + replacement + content[end:]
    additions = "".join(block for block in pending.values() if block).replace("\n", newline)
    if additions:
        if flow:
            mapping = yaml.safe_load(content)
            appended = yaml.safe_load(additions)
            index = yaml.compose(content, Loader=yaml.SafeLoader).end_mark.index - 1
            fields = json.dumps(appended, default=_json_scalar)[1:-1]
            content = content[:index] + (", " if mapping else "") + fields + content[index:]
            yaml.safe_load(content)
            return content
        end_token = next((t for t in yaml.scan(content, Loader=yaml.SafeLoader)
                          if isinstance(t, yaml.DocumentEndToken)), None)
        index = end_token.start_mark.index if end_token else len(content)
        prefix = content[:index]
        content = prefix + (newline if prefix and not prefix.endswith("\n") else "") + additions + content[index:]
    # Validate the candidate before replacement, including span-boundary mistakes.
    yaml.safe_load(content)
    return content


def record_setup_concluded(receipt: SetupReceipt, env: Optional[dict] = None) -> int:
    """Stamp `setup_concluded_at` plus the `setup_receipt` block in ONE atomic write.

    Preserve the first stamp, refresh successful evidence and clear withheld state.
    Invalid state and failed replacements leave prior evidence intact.
    """
    state_file = _state_file(env)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        content, data, root = _read_outcome(state_file)
        if not content:
            content = _SEED_HEADER
        if data.get("setup_concluded_at") and not any(
            key in data for key in ("setup_receipt", "setup_withheld")
        ) and "codex_runtime" not in receipt.phases_ran:
            # Historical stamp-only files retain their original base-install evidence.
            return 0
        wanted = yaml.safe_load(_receipt_block(receipt))["setup_receipt"]
        if (data.get("setup_concluded_at") and data.get("setup_receipt") == wanted
                and "setup_withheld" not in data):
            return 0
        updates = {"setup_receipt": _receipt_block(receipt), "setup_withheld": ""}
        if not data.get("setup_concluded_at"):
            updates["setup_concluded_at"] = f"setup_concluded_at: {now}\n"
        candidate = _merge_outcome(content, root, updates)
        if candidate != content:
            _atomic_write(state_file, candidate)
    except (OSError, UnicodeError, yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"coordinator-setup-state: mktemp failed (record): {exc}\n")
        return 1
    print(f"Recorded successful setup receipt in {state_file}")
    return 0


def cmd_record(milestone: str, env: Optional[dict] = None) -> int:
    if not _is_milestone(milestone):
        sys.stderr.write(_USAGE)
        return 2
    if milestone == "setup_concluded":
        print(
            "setup_concluded_at is written by the installer at the end of a "
            "completed run; nothing recorded."
        )
        return 0
    state_file = _state_file(env)
    key = f"{milestone}_at"

    try:
        _seed_file_if_absent(state_file)
    except OSError as exc:
        sys.stderr.write(f"coordinator-setup-state: mktemp failed (seed): {exc}\n")
        return 1

    if _key_recorded(key, state_file):
        print(f"{key} already recorded; leaving unchanged.")
        return 0

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with open(state_file, encoding="utf-8") as fh:
            content = fh.read()
    except OSError as exc:
        sys.stderr.write(f"coordinator-setup-state: mktemp failed (record): {exc}\n")
        return 1

    key_present_re = re.compile(rf"^{re.escape(key)}:.*$", re.MULTILINE)
    if key_present_re.search(content):
        new_content = key_present_re.sub(f"{key}: {now}", content, count=1)
    else:
        if content and not content.endswith("\n"):
            content += "\n"
        new_content = content + f"{key}: {now}\n"

    try:
        _atomic_write(state_file, new_content)
    except OSError as exc:
        sys.stderr.write(f"coordinator-setup-state: mktemp failed (record): {exc}\n")
        return 1

    print(f"Recorded {key}: {now} in {state_file}")
    return 0


def cmd_check(milestone: str, env: Optional[dict] = None) -> int:
    if not _is_milestone(milestone):
        sys.stderr.write(_USAGE)
        return 2
    state_file = _state_file(env)
    return 0 if _key_recorded(f"{milestone}_at", state_file) else 1


def cmd_status(env: Optional[dict] = None) -> int:
    state_file = _state_file(env)
    if os.path.isfile(state_file):
        with open(state_file, encoding="utf-8") as fh:
            content = fh.read()
        sys.stdout.write(content)
        if re.search(r"^[a-z_]+_at:[ \t]+[^ \t#]", content, re.MULTILINE):
            return 0
        return 1
    print(f"No coordinator setup-state receipt at {state_file} (setup not concluded on this machine).")
    return 1


def cmd_auto_record_if_source_is_live(env: Optional[dict] = None) -> int:
    """Retired no-op: kept dispatchable while DoE's workstream-start still calls it."""
    return 0


def main(argv: List[str]) -> int:
    cmd = argv[0] if argv else ""
    if not cmd:
        sys.stderr.write(_USAGE)
        return 2

    try:
        return _dispatch(cmd, argv)
    except ValueError as exc:
        # A doubled CLAUDE_HOME reaches here from _claude_home_base. It is
        # reported on every subcommand that resolves a path: swallowing it is
        # how the receipt silently splits in the first place.
        sys.stderr.write(f"coordinator-setup-state: {exc}\n")
        return 2


def _dispatch(cmd: str, argv: List[str]) -> int:
    if cmd == "record":
        milestone = argv[1] if len(argv) > 1 else ""
        return cmd_record(milestone)
    if cmd == "check":
        milestone = argv[1] if len(argv) > 1 else ""
        return cmd_check(milestone)
    if cmd == "status":
        return cmd_status()
    if cmd == "withheld":
        return cmd_withheld()
    if cmd == "auto-record-if-source-is-live":
        return cmd_auto_record_if_source_is_live()
    if cmd in ("--help", "-h"):
        sys.stderr.write(_USAGE)
        return 2

    sys.stderr.write(_USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
