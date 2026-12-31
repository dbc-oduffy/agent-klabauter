"""coordinator_core.hooks.block_unenumerated_agent_type -- PreToolUse(Agent)
hard-deny guard closing the unenumerated-`subagent_type` loophole.

THE HOLE THIS CLOSES. Coordinator's guards and its catering (Bash
confinement, plan-body write confinement, review-sidecar provisioning,
`contract_blocks` doctrine injection, tier/model policy) are all keyed to a
CLOSED, curated roster of agent types. A dispatcher can mint an arbitrary
`subagent_type` at dispatch time, and every one of the eight roster-keyed
sites this plan's census found fails OPEN on a lookup-miss -- an invented
type is simultaneously LESS governed (no Bash confinement, no plan-body
confinement) and LESS instructed (no `do-not-commit`, no guard-encounter
framing) than any agent in the stable. Measured live: a dispatch naming
`hookprobe-named` ran with `permissionMode: bypassPermissions` and zero
catering. See docs/plans/2026-08-10-deny-unenumerated-agent-types-at-dispatch.md
§ Problem / § Why a hard deny.

THE ROSTER IS THE UNION OF THREE SOURCES (AC3) -- NOT the coordinator-
authored set alone. A `coordinator:`-prefixed-only roster is a
self-inflicted fleet outage: it denies every `Explore`, `Plan`,
`general-purpose`, and every plugin agent on first dispatch. Verified at
HEAD (this plan's own review pass): (a)+(b) alone is 100%
`coordinator:`-prefixed and excludes all harness built-ins and 14 plugin
agents.

    (a) the four map keys of DoE's `coordinator/subagent-sandbox-policy.yaml`
        (`report_sidecar`, `report_type_map`, `contract_blocks`,
        `dispatch_tier`) -- resolved via `_load_policy_roster`.
    (b) the agent definitions under DoE's `coordinator/agents/*.md`, keyed
        `coordinator:<name-frontmatter-field>` -- resolved via
        `_load_agents_roster`.
    (c) `_HARNESS_BUILTIN_TYPES` (Anthropic-owned harness built-ins, not
        coordinator-enumerable from (a)/(b) -- these are observed in this
        session's own agent roster, not coordinator doctrine), PLUS plugin
        agents on the discovery path (`~/.claude/plugins/**/agents/*.md`,
        keyed `<plugin-namespace>:<stem>`) -- resolved via
        `_load_plugin_roster`.

FAIL CLOSED, but only on the two PEER-REPO sources ((a)/(b)). An unreadable
or empty DoE-side roster DENIES -- getting this backwards silently restores
the loophole. The plugin half of (c) is LOCAL install state (this machine's
own `~/.claude/plugins/`), not a live peer-repo checkout someone else could
be mid-rebase on, so an absent/unreadable plugins directory degrades to an
EMPTY plugin contribution rather than a roster-load failure -- `_HARNESS_
BUILTIN_TYPES` alone already guarantees the resolved roster is never empty
by construction, so this asymmetry cannot itself trigger the empty-roster
fail-closed leg below.

AC10 -- THE ROSTER-LOAD-FAILURE REASON IS SELF-DESCRIBING. Every `_RosterError`
names the exact path attempted and distinguishes MISSING ENTIRELY (the path
does not exist -- a path/install defect) from PRESENT BUT UNPARSEABLE/
UNREADABLE (an OSError or YAMLError reading a path that exists -- a
peer-repo edit in flight, e.g. mid-rebase on the coordinator-content-repo checkout), so an
operator debugs the two differently without reading source. Deliberately NO
last-good cache as the mitigation -- a stale cache would silently re-open
the loophole for a type deleted from the roster, which is a new pattern
this plan's own anti-scope forbids; the self-describing reason is the whole
mitigation.

DENY ENVELOPE -- copied in shape, not reinvented, from DoE's
`coordinator/hooks/scripts/block-dispatch-suite-invocation.py`
(`_precision_deny_envelope` / its deny writer): `hookSpecificOutput` with
`permissionDecision: "deny"` + `permissionDecisionReason`, exit 0 on the
standalone-script path. This module reuses `coordinator_core._hook_envelope.
deny()`, which builds exactly that shape (plus this repo's own provenance
stamp -- see that module's docstring).

AC2 -- OVERRIDE MARKER. A `COORDINATOR-OVERRIDE-UNENUMERATED-AGENT-TYPE:
<reason>` line, own line, non-empty reason, read off the dispatch prompt --
same pattern as `block-dispatch-suite-invocation.py`'s own
`COORDINATOR-OVERRIDE-DISPATCH-SUITE-GUARD: <reason>` hatch. No new pattern
per PM constraint ("we don't need new patterns here"). The marker still
EXISTS and the short-circuit logic still honors it (`_OVERRIDE_MARKER_PREFIX`
/ `_OVERRIDE_MARKER_RE` / `_has_override_marker`, unchanged) -- it is
deliberately NOT disclosed in ANY rendered reason text this module returns,
including `_unenumerated_deny_reason`'s deny text (2026-08-13 guard-messages
fix) and the four roster-load-failure reasons `resolve_roster()` returns
plus the two `resolve_model_pins()` returns via the same fail-closed legs
(C12b residual, same date): this marker is agent-writable bypass text the
denied dispatcher pastes into ITS OWN NEXT PROMPT, and the module's own
INPUT TRUST rule already refuses to READ agent-writable state -- announcing
the marker in any of these messages hands the agent the bypass in the same
breath the guard refused it. A human operator who needs the hatch still has
it via source/doctrine; these messages just stop teaching it. Do not restore
a hint at any of these call sites -- if you're tempted to, the marker is
still fully functional, just undisclosed.

INPUT TRUST. `subagent_type`, `name`, and `prompt` are read from `tool_input`
ONLY -- never `dispatched-agents.txt` column 3, which the governed agent can
write.

AC4 -- the deny fires identically whether or not `name` is present; `name`
only changes the deny message's wording, never the decision.

Two entrypoints:
    check(payload) -- pure function, `Dict[str, Any] -> Optional[Dict]`,
        matching this package's own `bash_guards.*` `check()` idiom. Used by
        this repo's tests and by any in-process caller.
    main()          -- stdin-JSON / stdout-JSON / exit-0 standalone script,
        matching DoE's `block-dispatch-suite-invocation.py` calling
        convention, for direct `hooks.json` registration on the Agent
        matcher (DoE-side wiring; out of scope for this chunk).

Spec backlink: pln-deny-unenumerated-agent-types-e56d1b § C1 / AC1-AC4 / AC10

COMPOSITION WITH `enforce_agent_model_pin` (2026-08-11). Once this module's
own enumeration verdict comes back clean (roster resolved AND `subagent_type`
enumerated), `check()` delegates to `coordinator_core.hooks.
enforce_agent_model_pin.check(payload)` and relays its return value verbatim.
Order matters: an unenumerated type must still deny with THIS module's
enumeration reason, never the pin module's reason -- the delegation only
happens on the enumerated-pass leg, never on a deny leg. This module's own
`COORDINATOR-OVERRIDE-UNENUMERATED-AGENT-TYPE:` marker short-circuits BEFORE
the pin leg is ever reached (one hatch, one meaning) -- it already returns
`None` earlier in `check()`, before the roster lookup that gates the
delegation. WHY compose into this seam rather than register a second one:
registration is DoE-side (`coordinator/hooks/hooks.json`), and reusing the
one already-registered `PreToolUse(Agent)` entry lands the pin guard live
with no cross-repo registration ask. The import is function-local inside
`check()` -- `enforce_agent_model_pin` imports `resolve_model_pins` from
this module, so a module-level import here would be circular.

COMPOSITION WITH `block_ungranted_opus_subagent` (2026-09-18). A THIRD leg,
chained after `enforce_agent_model_pin`, on the identical enumerated-pass
condition: a pin-fidelity DENY from `enforce_agent_model_pin` short-circuits
and returns immediately (that violation is reported, the Opus-tier gate
never runs on top of it -- one deny per fire, and the pin violation is
already the more specific fact); otherwise
`block_ungranted_opus_subagent.check(payload)` runs and, if IT denies, that
result wins over whatever `enforce_agent_model_pin` returned (including a
non-blocking advisory-allow for a downward override -- a genuine Opus/Fable
gate deny always outranks an advisory). If neither leg denies, the pin
module's own result (`None` or an advisory-allow) is returned unchanged.
Same "why compose here" reasoning as the pin leg: no new `PreToolUse(Agent)`
registration needed, DoE-side wiring is untouched. See that module's own
docstring for the Opus/Fable persona-or-grant rule it enforces.

COMPOSITION WITH `hand_dispatch_deny`. `check()` runs
`hooks.hand_dispatch_deny.hand_dispatch_deny` before the roster leg: a deny is
returned at once (no roster read), a warn-level advisory is merged onto the
later legs' result. The leg lives here because this is the one PreToolUse(Agent) engine leg DoE
already runs; no new registration is needed.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, Optional, Tuple

import yaml

from coordinator_core._hook_envelope import deny, no_advisory, payload_of
from coordinator_core.content_root import read_content_root
from coordinator_core.install.plugin_root_trust import RETIRED_MARKET, RETIRED_PLUGIN_KEY
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level

GUARD_NAME = "block-unenumerated-agent-type"
CLASS = "hard-deny"
MATCHERS = ("Agent",)

#: AC2 -- deliberately hyphenated (own convention, matches the sibling
#: DoE guard's own marker), anchored to line start (leading whitespace
#: allowed), case-sensitive, requires a non-empty (non-whitespace-only)
#: reason. Honored only in `tool_input["prompt"]` -- the text the
#: dispatching caller authored in THIS tool call, never a value read from
#: disk.
_OVERRIDE_MARKER_PREFIX = "COORDINATOR-OVERRIDE-UNENUMERATED-AGENT-TYPE:"
_OVERRIDE_MARKER_RE = re.compile(
    r"^[ \t]*" + re.escape(_OVERRIDE_MARKER_PREFIX) + r"[ \t]*(\S.*)?$",
    re.MULTILINE,
)

#: (c), harness leg -- the Anthropic-owned built-in agent types observed in
#: this session's own agent roster. WHY a frozenset here rather than
#: derived from (a)/(b): these are harness-owned, not coordinator-authored
#: doctrine -- neither `subagent-sandbox-policy.yaml` nor
#: `coordinator/agents/*.md` enumerates them, because coordinator does not
#: own or ship them. Denying a dispatch of any of these is precisely the
#: self-inflicted fleet outage this plan exists to avoid (AC3).
#: `fork` is a harness DISPATCH SHAPE, not an agent definition -- the Agent
#: tool's own `subagent_type` schema documents it: "`fork` forks yourself
#: (the fork inherits your full conversation context and always runs on
#: your model -- a `model` override is ignored); any other type -- or
#: omitting it -- starts a fresh agent." Confirmed by live measurement, not
#: only by reading the schema: coordinator-content-repo-em measured a real fork dispatch
#: reaching `PreToolUse(Agent)` with `subagent_type` as the literal string
#: `"fork"`. It never materializes as a file under any of the three
#: filesystem legs ((a) policy map keys, (b) coordinator/agents/*.md, (c)
#: plugin agents/*.md) -- there is no agent definition to discover, only a
#: harness-level fork-yourself instruction -- so it is unreachable by
#: roster discovery by construction and must be hardcoded here.
#: `workflow-subagent` is the identity the harness stamps on an agent a
#: Workflow script spawns without naming an `agentType` -- measured live, not
#: read from a schema: a headless EM fired a hand-authored Workflow and both of
#: its agents reached `PreToolUse(Bash)` as `agent_type: "workflow-subagent"`.
#: Like `fork` it has no agent-definition file on any filesystem leg. Off the
#: roster, the reviewer Bash guard's roster-absence leg confined every such
#: agent to read-only Tier A, so a workflow's executors could edit code but
#: never run the tests or typecheck that verify it.
_HARNESS_BUILTIN_TYPES: FrozenSet[str] = frozenset({
    "claude",
    "claude-code-guide",
    "general-purpose",
    "Explore",
    "Plan",
    "statusline-setup",
    "fork",
    "workflow-subagent",
})

#: What the harness runs when an Agent call omits `subagent_type`.
_HARNESS_DEFAULT_TYPE = "general-purpose"


def resolve_subagent_type(tool_input: Dict[str, Any]) -> str:
    """The type an Agent dispatch will actually run as. Every PreToolUse(Agent)
    leg must key on this, never on the raw field: an omitted type is the
    harness default, and treating it as "nothing to check" is the hole every
    model guard fell through."""
    value = tool_input.get("subagent_type")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _HARNESS_DEFAULT_TYPE

#: (c), plugin leg -- the ONLY top-level `~/.claude/plugins/<entry>`
#: directory name that must never be walked for `agents/*.md`.
#: `_pre-refresh-snapshots` holds pre-refresh backups of plugin trees,
#: including agents deleted from the live plugin -- walking it would
#: resurrect a deleted agent type into the roster. `cache/` and
#: `marketplaces/` were EXCLUDED here before this same-day fix and that was
#: the AC3 regression a coordinator measurement caught live: `cache/` is
#: where most installed plugin agents actually materialize (`installed_
#: plugins.json` almost always points `installPath` at a `cache/<marketplace>/
#: <plugin>/<version>` directory, never the un-cached plugin source), so
#: excluding it silently dropped `example-retrieval-repo:*` and `feature-dev:*` (a
#: Tier-4-named dispatch type) from the roster. `data/` stays excluded only
#: in the sense that it has no `agents/` subtree to find -- walking it is
#: harmless and cheap, so it is no longer special-cased at all.
_PLUGIN_ROSTER_EXCLUDED_TOP_DIRS: FrozenSet[str] = frozenset({
    "_pre-refresh-snapshots",
})

#: The four `subagent-sandbox-policy.yaml` catering maps this plan's own
#: census names (AC3/AC7) -- every key or list-member across all four
#: contributes to roster source (a). `report_sidecar`/`bash_policy` are
#: `list[str]`-or-`dict[str, ...]` shaped depending on section; handled
#: uniformly by `_load_policy_roster` below.
_POLICY_MAP_NAMES = ("report_sidecar", "report_type_map", "contract_blocks", "dispatch_tier")

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?\n)---\s*(?:\n|\Z)", re.DOTALL)

_UNSET = object()


class _RosterError(Exception):
    """Internal signal carrying a self-describing roster-load failure
    reason (AC10) -- never escapes this module; `resolve_roster` catches it
    and turns it into the `(None, reason)` fail-closed return.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _extract_frontmatter(text: str) -> Optional[dict]:
    """Return the parsed YAML frontmatter block of `text`, or None if
    `text` carries no `---`-delimited block at its start, or the block does
    not parse to a mapping. Never raises.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None
    try:
        data = _safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _safe_load(text: str) -> Any:
    """`yaml.safe_load` through libyaml's loader when PyYAML has it (same safe construction, ~10x faster)."""
    return yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))  # noqa: S506


_POLICY_ROSTER_CACHE: "Dict[str, Tuple[Tuple[int, int], FrozenSet[str]]]" = {}
_FRONTMATTER_CACHE: "Dict[str, Tuple[Tuple[int, int], Optional[dict]]]" = {}


def _frontmatter_of(md_path: Path) -> Optional[dict]:
    """Parsed frontmatter of `md_path`, memoized on its (mtime_ns, size).

    A roster resolve re-reads every agent file (~160 pure-Python YAML parses
    per Bash call from a subagent); the stat check keeps a peer's edit visible
    on the next call. Raises OSError exactly as `read_text` did. The returned
    dict is shared: callers must not mutate it.
    """
    st = md_path.stat()
    sig = (st.st_mtime_ns, st.st_size)
    key = str(md_path)
    hit = _FRONTMATTER_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    fm = _extract_frontmatter(md_path.read_text(encoding="utf-8"))
    _FRONTMATTER_CACHE[key] = (sig, fm)
    return fm


def _content_candidates(content_root: str, leaf: str) -> "list[Path]":
    """`leaf` under each on-disk shape the plugin content root takes, in
    probe order: a dev clone nests it under `coordinator/`, a
    marketplace/OSS-mirror clone holds it directly at the root.

    Same two candidates and the same order as
    `subagent_sandbox.provision_report.resolve_plugin_root` rung 2 and
    `http_hook_forwarder._compute_plugin_root`, and for the same reason
    those exist. Callers probe for THEIR OWN artifact across the pair
    rather than for a bare `coordinator/` directory: on a dev-clone box
    that directory can exist holding only `bin`, which is exactly the
    stand-in trap `resolve_plugin_root`'s docstring records. Hard-coding
    the first candidate alone made both roster sources raise
    `_RosterError` on every mirror install -- fail-closed, so the guard
    correctly identified an install defect and then refused every
    `coordinator:*` dispatch because of it.
    """
    base = Path(content_root)
    return [base / "coordinator" / leaf, base / leaf]


def _shown(path: Path, content_root: str) -> str:
    """`path` as the content-root-relative POSIX string a deny reason may carry;
    a reason never renders a machine-absolute path."""
    try:
        rel = path.relative_to(Path(content_root))
    except ValueError:
        return path.name
    return "<content-root>/" + rel.as_posix()


def _load_policy_roster(content_root: str) -> FrozenSet[str]:
    """Roster source (a) -- the union of all `subagent_type` keys/members
    across `subagent-sandbox-policy.yaml`'s four catering maps.

    Fail-CLOSED (raises `_RosterError`, self-describing per AC10) on: the
    file missing entirely, an OSError reading it, a YAMLError parsing it,
    or a non-mapping top-level document. A per-section shape mismatch (a
    map name present but not a dict/list) is tolerated and simply
    contributes nothing from that one section -- the four maps are
    independently shaped and a malformed one should not blank the other
    three.
    """
    candidates = _content_candidates(content_root, "subagent-sandbox-policy.yaml")
    policy_path = next((c for c in candidates if c.is_file()), None)
    if policy_path is None:
        raise _RosterError(
            "roster source MISSING ENTIRELY (path/install defect): "
            + " and ".join(_shown(c, content_root) for c in candidates)
            + " do not exist."
        )
    try:
        st = policy_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        hit = _POLICY_ROSTER_CACHE.get(str(policy_path))
        if hit is not None and hit[0] == sig:
            return hit[1]
        raw = policy_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _RosterError(
            "roster source present but UNREADABLE (peer-repo edit in "
            f"flight?): {_shown(policy_path, content_root)} -- OSError: {exc.strerror or type(exc).__name__}"
        ) from exc
    try:
        data = _safe_load(raw)
    except yaml.YAMLError as exc:
        raise _RosterError(
            "roster source present but UNPARSEABLE (peer-repo edit in "
            f"flight?): {_shown(policy_path, content_root)} -- YAMLError: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise _RosterError(
            "roster source present but UNPARSEABLE (top-level YAML "
            f"document is not a mapping): {_shown(policy_path, content_root)}"
        )

    keys: set = set()
    for map_name in _POLICY_MAP_NAMES:
        section = data.get(map_name)
        if isinstance(section, dict):
            keys.update(str(k) for k in section.keys())
        elif isinstance(section, list):
            keys.update(str(v) for v in section)
    roster = frozenset(keys)
    _POLICY_ROSTER_CACHE[str(policy_path)] = (sig, roster)
    return roster


def _scan_agents_frontmatter(content_root: str) -> Dict[str, Tuple[dict, Path]]:
    """Shared scan behind BOTH roster source (b) (`_load_agents_roster`) and
    `resolve_model_pins()` (`coordinator_core.hooks.enforce_agent_model_pin`)
    -- one walk of `coordinator/agents/*.md`, not two frontmatter readers.
    Returns `{"coordinator:<name>": (full_frontmatter_dict, md_path)}`.

    Fail-CLOSED (raises `_RosterError`, self-describing per AC10) on: the
    directory missing entirely, or an OSError listing it. An individual
    unreadable or frontmatter-less file is skipped, not fatal -- one
    corrupt agent file must not blank the roster for the other 32.
    """
    candidates = _content_candidates(content_root, "agents")
    agents_dir = next((c for c in candidates if c.is_dir()), None)
    if agents_dir is None:
        raise _RosterError(
            "roster source MISSING ENTIRELY (path/install defect): "
            + " and ".join(_shown(c, content_root) for c in candidates)
            + " are not directories."
        )
    try:
        files = sorted(agents_dir.glob("*.md"))
    except OSError as exc:
        raise _RosterError(
            "roster source present but UNREADABLE (peer-repo edit in "
            f"flight?): {_shown(agents_dir, content_root)} -- OSError: {exc.strerror or type(exc).__name__}"
        ) from exc

    entries: Dict[str, Tuple[dict, Path]] = {}
    for md_path in files:
        try:
            fm = _frontmatter_of(md_path)
        except OSError:
            continue  # unreadable agent-md file; skip it
        if not fm:
            continue
        name = fm.get("name")
        if isinstance(name, str) and name.strip():
            entries["coordinator:" + name.strip()] = (fm, md_path)
    return entries


def _load_agents_roster(content_root: str) -> FrozenSet[str]:
    """Roster source (b) -- `coordinator:<name>` for every `coordinator/
    agents/*.md` frontmatter `name:` field, keyed as the policy file itself
    keys them (confirmed at HEAD: `name: executor` in the frontmatter,
    `coordinator:executor` as the policy map key).

    Thin wrapper over `_scan_agents_frontmatter` -- see that function for
    the fail-closed contract this inherits unchanged.
    """
    return frozenset(_scan_agents_frontmatter(content_root).keys())


def _repo_style_plugin_pairs(plugins_root: Path) -> "list[Tuple[str, Path]]":
    """Leg 1 -- `~/.claude/plugins/<repo>/<namespace>/agents/*.md`, namespace
    = the directory directly containing the matched `agents/` folder (e.g.
    `game-dev:staff-game-dev`). Walks every top-level entry EXCEPT `cache/`
    and `marketplaces/` (each has its own dedicated, differently-shaped leg
    below -- a generic recursive sweep over them would read their *version*
    or *marketplace* path segment as the namespace, which is wrong) and
    `_pre-refresh-snapshots` (see `_PLUGIN_ROSTER_EXCLUDED_TOP_DIRS`).

    Returns `(key, md_path)` pairs, not a set of keys -- `_repo_style_
    plugin_roster` (roster leg (c)) and `resolve_model_pins()`'s plugin half
    (this module's own pin leg) both need the path; the former derives its
    key-only set from this, the latter reads frontmatter off the path.
    """
    pairs: "list[Tuple[str, Path]]" = []
    try:
        top_entries = sorted(plugins_root.iterdir())
    except OSError:
        return pairs
    for top in top_entries:
        if (
            top.name in _PLUGIN_ROSTER_EXCLUDED_TOP_DIRS
            or top.name in ("cache", "marketplaces")
            or not top.is_dir()
        ):
            continue
        # Bounded to the two documented depths, never `**`: a plugin dir can be a whole
        # repo checkout (scratch/, state/warp/), and an unbounded walk on every Bash call
        # saturated Machine-a's warm pool on 2026-11-06 (11.2s per call, then a hang restart).
        try:
            agent_files = list(top.glob("agents/*.md")) + list(top.glob("*/agents/*.md"))
        except OSError:
            continue  # unreadable marketplace dir; skip it
        for md_path in agent_files:
            try:
                rel_parts = md_path.relative_to(top).parts
            except ValueError:
                continue  # path not under top; skip it
            if len(rel_parts) < 2 or rel_parts[-2] != "agents":
                continue
            namespace = top.name if len(rel_parts) == 2 else rel_parts[-3]
            if f"{namespace}@{top.name}" == RETIRED_PLUGIN_KEY:
                continue
            pairs.append((f"{namespace}:{md_path.stem}", md_path))
    return pairs


def _repo_style_plugin_roster(plugins_root: Path) -> "set":
    """Thin key-only wrapper over `_repo_style_plugin_pairs` -- see that
    function's docstring for the walk itself.
    """
    return {key for key, _ in _repo_style_plugin_pairs(plugins_root)}


def _cache_style_plugin_pairs(plugins_root: Path) -> "list[Tuple[str, Path]]":
    """Leg 2 -- `~/.claude/plugins/cache/<marketplace>/<plugin>/<version>/
    agents/*.md`, namespace = `<plugin>` (NOT `<version>` -- a plain
    top-relative sweep would read the version hash/tag as the namespace,
    which is the concrete regression measured live: `cache/claude-plugins-
    official/feature-dev/abdaf0fadd68/agents/code-explorer.md` must resolve
    to `feature-dev:code-explorer`, not `abdaf0fadd68:code-explorer`).
    Multiple cached versions of the same plugin (feature-dev alone has 5
    version dirs on the measuring box) all contribute to the same
    `<plugin>` namespace -- a stale extra version's agent set is harmless
    (union, not overwrite), a missing one is the outage this leg exists to
    close.

    Returns `(key, md_path)` pairs -- see `_repo_style_plugin_pairs`'s
    docstring for why.
    """
    pairs: "list[Tuple[str, Path]]" = []
    cache_root = plugins_root / "cache"
    if not cache_root.is_dir():
        return pairs
    try:
        matches = list(cache_root.glob("*/*/*/agents/*.md"))
    except OSError:
        return pairs
    for md_path in matches:
        try:
            parts = md_path.relative_to(cache_root).parts
        except ValueError:
            continue  # path not under cache_root; skip it
        # (marketplace, plugin, version, "agents", stem.md)
        if len(parts) != 5 or parts[3] != "agents" or f"{parts[1]}@{parts[0]}" == RETIRED_PLUGIN_KEY:
            continue
        namespace = parts[1]
        pairs.append((f"{namespace}:{md_path.stem}", md_path))
    return pairs


def _cache_style_plugin_roster(plugins_root: Path) -> "set":
    """Thin key-only wrapper over `_cache_style_plugin_pairs`."""
    return {key for key, _ in _cache_style_plugin_pairs(plugins_root)}


def _marketplace_style_plugin_pairs(plugins_root: Path) -> "list[Tuple[str, Path]]":
    """Leg 3 -- `~/.claude/plugins/marketplaces/<marketplace>/plugins/
    <plugin>/agents/*.md`, namespace = `<plugin>`. Returns `(key, md_path)`
    pairs -- see `_repo_style_plugin_pairs`'s docstring for why.
    """
    pairs: "list[Tuple[str, Path]]" = []
    marketplaces_root = plugins_root / "marketplaces"
    if not marketplaces_root.is_dir():
        return pairs
    try:
        matches = list(marketplaces_root.glob("*/plugins/*/agents/*.md"))
    except OSError:
        return pairs
    for md_path in matches:
        try:
            parts = md_path.relative_to(marketplaces_root).parts
        except ValueError:
            continue  # path not under marketplaces_root; skip it
        # (marketplace, "plugins", plugin, "agents", stem.md)
        if len(parts) != 5 or parts[1] != "plugins" or parts[3] != "agents":
            continue
        if f"{parts[2]}@{parts[0]}" == RETIRED_PLUGIN_KEY:
            continue
        namespace = parts[2]
        pairs.append((f"{namespace}:{md_path.stem}", md_path))
    return pairs


def _marketplace_style_plugin_roster(plugins_root: Path) -> "set":
    """Thin key-only wrapper over `_marketplace_style_plugin_pairs`."""
    return {key for key, _ in _marketplace_style_plugin_pairs(plugins_root)}


def _install_roots(manifest_key: str, install_path: str) -> "list[Path]":
    """`installPath`, then the nested plugin directory its `marketplace.json` names; never raises."""
    root = Path(install_path)
    roots = [root]
    try:
        from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _marketplace_entry_root

        nested = _marketplace_entry_root(manifest_key, root) if root.is_dir() else root
    except Exception:  # noqa: BLE001 -- a roster read never denies the fleet on a lookup failure
        return roots
    if nested != root:
        roots.append(nested)
    return roots


def _manifest_style_plugin_pairs(plugins_root: Path) -> "list[Tuple[str, Path]]":
    """Leg 4 -- the authoritative `installed_plugins.json` manifest
    (`version: 2`): `plugins["<plugin>@<marketplace>"]` -> list of entries
    each carrying `installPath`, a plugin ROOT (not always the `agents/`
    parent -- measured live on the reporting machine (illustrative example
    only, never read at runtime -- abs-path-ok: docstring example, not a
    live path): `project-rag@project-rag`'s `installPath` was an absolute
    drive-lettered path outside `.claude/plugins`, and its agents lived
    under `<installPath>/plugin/agents/`, one level deeper than
    `<installPath>/agents/`). Namespace = the part of the manifest key
    before `@`. Probes
    BOTH `<installPath>/agents/*.md` and `<installPath>/plugin/agents/*.md`
    per entry.

    Degrades to empty on ANY manifest-read/parse failure -- a malformed or
    unreadable `installed_plugins.json` must NOT deny the fleet; the
    filesystem legs above already cover every install this manifest could
    have named, so losing this one leg costs nothing but a possibly-stale
    extra key it would otherwise have deduplicated for free.

    Returns `(key, md_path)` pairs -- see `_repo_style_plugin_pairs`'s
    docstring for why.
    """
    pairs: "list[Tuple[str, Path]]" = []
    manifest_path = plugins_root / "installed_plugins.json"
    if not manifest_path.is_file():
        return pairs
    try:
        import json as _json

        manifest = _json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return pairs
    if not isinstance(manifest, dict):
        return pairs
    plugins_section = manifest.get("plugins")
    if not isinstance(plugins_section, dict):
        return pairs

    for manifest_key, entries in plugins_section.items():
        if not isinstance(manifest_key, str) or "@" not in manifest_key or manifest_key == RETIRED_PLUGIN_KEY:
            continue
        namespace = manifest_key.split("@", 1)[0]
        if not namespace or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            install_path = entry.get("installPath")
            if not isinstance(install_path, str) or not install_path:
                continue
            for install_root in _install_roots(manifest_key, install_path):
                for candidate_agents_dir in (install_root / "agents", install_root / "plugin" / "agents"):
                    if not candidate_agents_dir.is_dir():
                        continue
                    try:
                        agent_files = list(candidate_agents_dir.glob("*.md"))
                    except OSError:
                        continue  # unreadable agents dir; skip it
                    for md_path in agent_files:
                        pairs.append((f"{namespace}:{md_path.stem}", md_path))
    return pairs


def _manifest_style_plugin_roster(plugins_root: Path) -> "set":
    """Thin key-only wrapper over `_manifest_style_plugin_pairs`."""
    return {key for key, _ in _manifest_style_plugin_pairs(plugins_root)}


def _plugin_agent_pairs(home: Optional[str]) -> "list[Tuple[str, Path]]":
    if not home:
        return []
    plugins_root = Path(home) / ".claude" / "plugins"
    if not plugins_root.is_dir():
        return []
    return (
        _repo_style_plugin_pairs(plugins_root)
        + _cache_style_plugin_pairs(plugins_root)
        + _marketplace_style_plugin_pairs(plugins_root)
        + _manifest_style_plugin_pairs(plugins_root)
    )


def _scan_plugin_agents_frontmatter(home: Optional[str]) -> Dict[str, Tuple[dict, Path]]:
    """Plugin half of roster source (c), frontmatter-carrying variant --
    reuses the same four legs `_load_plugin_roster` unions (via each leg's
    `_..._pairs` helper, not a fifth walk) but keeps the `md_path` per key
    and parses its frontmatter, exactly as `_scan_agents_frontmatter` does
    for leg (b). Feeds `resolve_model_pins()`'s plugin contribution -- see
    that function's docstring for the `inherit`/unorderable-value handling
    applied to what this returns.

    NEVER raises -- matches `_load_plugin_roster`'s own local-install-state
    posture (module docstring "FAIL CLOSED, but only on the two PEER-REPO
    sources"): an absent/unreadable plugins tree, or an individual
    unreadable/frontmatter-less agent file, degrades to a smaller (or
    empty) contribution, never a roster-load failure.

    Excludes `_PLUGIN_ROSTER_EXCLUDED_TOP_DIRS` identically to the roster
    walk -- a pin read out of `_pre-refresh-snapshots` would be a pin for
    an agent that may no longer exist, the same stale-cache hazard the
    module docstring already forbids for the roster itself.
    """
    entries: Dict[str, Tuple[dict, Path]] = {}
    for key, md_path in _plugin_agent_pairs(home):
        try:
            fm = _frontmatter_of(md_path)
        except OSError:
            continue  # unreadable agent-md file; skip it
        if not fm:
            continue
        entries[key] = (fm, md_path)
    return entries


def _load_plugin_roster(home: Optional[str]) -> FrozenSet[str]:
    """Roster source (c), plugin leg -- union of the FOUR distinct layouts
    plugin agents materialize under on this fleet (AC3, same-day fix after
    a coordinator measurement caught two of them missing live):

        1. repo-style   `<repo>/<namespace>/agents/*.md`
        2. cache-style  `cache/<marketplace>/<plugin>/<version>/agents/*.md`
        3. marketplace-style `marketplaces/<marketplace>/plugins/<plugin>/agents/*.md`
        4. manifest     `installed_plugins.json` `installPath` (+ `plugin/` nesting)

    Best-effort at every leg, NEVER raises -- see module docstring "FAIL
    CLOSED, but only on the two PEER-REPO sources": this is local install
    state, an absent/unreadable plugins tree degrades to an empty
    contribution. The manifest leg (4) additionally degrades ALONE on its
    own parse failure without blanking legs 1-3 -- see that function's own
    docstring.

    All four legs are UNIONED, never replace one another: a plugin the
    manifest hasn't caught up with yet is still covered by the filesystem
    legs, and multiple cached versions of the same plugin all contribute
    (a stale extra key is harmless; a missing key is a fleet outage).
    """
    if not home:
        return frozenset()
    plugins_root = Path(home) / ".claude" / "plugins"
    if not plugins_root.is_dir():
        return frozenset()

    names: set = set()
    names |= _repo_style_plugin_roster(plugins_root)
    names |= _cache_style_plugin_roster(plugins_root)
    names |= _marketplace_style_plugin_roster(plugins_root)
    names |= _manifest_style_plugin_roster(plugins_root)
    return frozenset(names)


def _home_dir() -> Optional[str]:
    """Best-effort home-directory resolution for the plugin roster leg --
    `CLAUDE_HOME` first (this repo's established override convention),
    falling back to `HOME`/`USERPROFILE`. Returns None (never "") when
    unresolvable, matching `_load_plugin_roster`'s `if not home` guard.
    """
    return (
        os.environ.get("CLAUDE_HOME")
        or os.environ.get("HOME")
        or os.environ.get("USERPROFILE")
        or None
    )


def named_without_plugin_walk(agent_type: str) -> bool:
    """True when the policy map, the coordinator agents or the harness built-ins name `agent_type`.

    These sources answer from caches; `resolve_roster()` also walks every installed plugin tree.
    False is not a verdict: an unnamed type, an unresolved
    content root or an unreadable source all mean "ask `resolve_roster()`", which stays the only
    fail-closed answer. Both peer-repo sources are read even when the first names the type, so
    either one being unreadable still reaches that answer.
    """
    content_root = read_content_root()
    if not content_root:
        return False
    try:
        named = _load_policy_roster(content_root) | _load_agents_roster(content_root)
    except _RosterError:
        return False
    return agent_type in named or agent_type in _HARNESS_BUILTIN_TYPES


def resolve_roster(
    *, content_root: Any = _UNSET, home: Any = _UNSET
) -> Tuple[Optional[FrozenSet[str]], Optional[str]]:
    """Resolve the union-of-three roster (AC3).

    Returns `(roster, None)` on success, or `(None, reason)` on a
    fail-CLOSED roster-load failure (AC10) -- `reason` is self-describing:
    it names the resolved path(s) actually attempted and the underlying
    OS/parse error verbatim. It deliberately does NOT name the AC2 override
    marker (see module docstring "AC2 -- OVERRIDE MARKER"): the marker
    still exists and is still honored, it just is not disclosed here.

    `content_root`/`home` are injectable (default: real resolution via
    `read_content_root()` / `_home_dir()`) purely for test isolation --
    production callers never pass them.
    """
    if content_root is _UNSET:
        content_root = read_content_root()
    if home is _UNSET:
        home = _home_dir()

    if not content_root:
        return None, (
            "roster source MISSING ENTIRELY (path/install defect): the "
            "the content root is unresolved -- checked registry "
            "repos.content_root, <settings-home>/machine-local/.coordinator-content-root, "
            "${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root, and the installed "
            "plugin under ~/.claude/plugins/agent-coordinator. Sources (a) "
            "coordinator/subagent-sandbox-policy.yaml and (b) "
            "coordinator/agents/*.md cannot be read without it."
        )

    try:
        policy_roster = _load_policy_roster(content_root)
    except _RosterError as exc:
        return None, exc.reason

    try:
        agents_roster = _load_agents_roster(content_root)
    except _RosterError as exc:
        return None, exc.reason

    plugin_roster = _load_plugin_roster(home)

    roster = policy_roster | agents_roster | _HARNESS_BUILTIN_TYPES | plugin_roster
    if not roster:
        # Unreachable in practice (`_HARNESS_BUILTIN_TYPES` is a non-empty
        # constant), kept as an explicit fail-closed leg rather than an
        # assumption -- see module docstring "FAIL CLOSED".
        return None, (
            "roster resolved to the EMPTY SET despite no individual source "
            f"raising -- policy={sorted(policy_roster)!r} "
            f"agents={sorted(agents_roster)!r} "
            f"plugins={sorted(plugin_roster)!r}."
        )
    return roster, None


#: The plugin-walking resolver itself; a caller's replacement of `resolve_roster` is not this object.
PLUGIN_WALKING_RESOLVER = resolve_roster


def _declared_pin_value(raw: Any, order: Dict[str, int]) -> Optional[str]:
    """Return the declared frontmatter value if -- and only if -- it is a
    genuine pin (NEGATIVE SPEC, see `resolve_model_pins()`'s own docstring
    "`model: inherit` is not a pin" and "Unrecognized declared pin
    values"):

        - absent / not a string / empty or whitespace-only -> None.
        - `inherit` (case-insensitive) -> None. `inherit` means "take the
          parent's model/effort" -- it asserts no cost invariant, so it
          must never reach the comparator as a value to rank ANY passed
          override against.
        - not a member of `order` (this axis's recognized cost ordering,
          e.g. a third-party agent's `model: gpt4`) -> None. A DECLARED
          value this guard cannot rank is not the same case as a PASSED
          override it cannot rank (that leg still denies, unchanged, in
          `enforce_agent_model_pin._axis_verdict`) -- a guard cannot defend
          an invariant it cannot read.
        - otherwise -> the stripped value, a genuine pin.

    Do NOT special-case `inherit`/unorderable values at the comparison site
    -- omitting them here, before they ever reach the returned mapping, is
    the whole point: it lets them flow into the already-correct "no pin
    for that axis -> pass" leg with no second code path to keep in sync.
    """
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        return None
    if value.lower() == "inherit":
        return None
    if value not in order:
        return None
    return value


def _declared_model_value(fm: dict, order: Dict[str, int]) -> Optional[str]:
    """The model pin one frontmatter declares: a present `tier:` resolves through the
    claude column of the tier table (a malformed tier takes the fallback tier); with no
    `tier:` the `model:` value is read by `_declared_pin_value` (`inherit` stays unpinned).
    A resolved alias outside `order` (fable, mythos) is no pin."""
    if fm.get("tier") is not None:
        from coordinator_core.agent_pipe.model_tiers import resolve

        return _declared_pin_value(resolve("claude", fm["tier"])[1], order)
    return _declared_pin_value(fm.get("model"), order)


def resolve_model_pins(
    *, content_root: Any = _UNSET, home: Any = _UNSET
) -> Tuple[Optional[Dict[str, Dict[str, str]]], Optional[str]]:
    """Resolve `model`/`effort` pins declared in agent frontmatter across
    BOTH roster source (b) (`coordinator/agents/*.md`, keyed `coordinator:
    <name>`) and the plugin half of roster source (c) (`~/.claude/
    plugins/**/agents/*.md`, keyed by the same namespace:stem convention
    `_load_plugin_roster` uses). Consumed by `coordinator_core.hooks.
    enforce_agent_model_pin`.

    FAIL-CLOSED ASYMMETRY, INHERITED FROM `resolve_roster()` (module
    docstring "FAIL CLOSED, but only on the two PEER-REPO sources"): leg
    (b) reuses `_scan_agents_frontmatter`'s fail-closed contract unchanged
    -- an unreadable/missing `coordinator/agents/` denies here too (AC10
    self-describing reason; the AC2 override marker is deliberately NOT
    disclosed in it, same as `resolve_roster()` -- see that function's
    docstring and the module docstring "AC2 -- OVERRIDE MARKER"). The
    plugin leg is
    local install state, not a live peer-repo checkout: it is read via
    `_scan_plugin_agents_frontmatter`, which NEVER raises, so an absent or
    unreadable `~/.claude/plugins/` degrades this leg to an EMPTY
    contribution -- fewer pins, never a roster-load failure and never a
    deny on that account alone.

    NEGATIVE SPEC -- `model: inherit` IS NOT A PIN. 81 `model: inherit`
    declarations exist across the installed plugin trees at last
    measurement. `inherit` asserts no cost invariant (it means "take the
    parent's model"), so ANY passed `model` against an `inherit`
    declaration is legitimate and must pass silently. This is handled by
    OMITTING the axis from the returned mapping (see `_declared_pin_value`)
    -- a future reader must not "complete" `_MODEL_ORDER`/`_EFFORT_ORDER` by
    ranking `inherit` into them; there is no rank that would be correct.

    NEGATIVE SPEC -- AN UNRECOGNIZED DECLARED VALUE IS NOT THE SAME CASE AS
    AN UNRECOGNIZED PASSED VALUE. Plugin agents are third-party and their
    frontmatter is not coordinator-governed (at least one carries `model:
    gpt4`, author-marked invalid in its own comment). A passed override
    this guard cannot rank still denies unconditionally (unchanged, in
    `enforce_agent_model_pin`'s comparator) -- that is the conservative,
    cost-protective direction. A DECLARED pin value this guard cannot rank
    is the opposite risk direction: denying every dispatch of a
    third-party agent because its author typed a non-Claude model name
    would be a fleet outage caused by someone else's typo, not a
    dispatcher's cost-escalating override. So this leg omits the axis
    (`_declared_pin_value` returns None) rather than denying -- same
    treatment as `inherit`, deliberately asymmetric with the passed-value
    leg.

    Each returned entry carries the pinned axis value(s) present
    (`"model"`/`"effort"`, only the keys actually a genuine pin per
    `_declared_pin_value`) plus `"_source_path"` -- the resolved agent
    definition path, POSIX-slashed, for the deny message's `<resolved
    from: ...>` line (INPUT TRUST note in `enforce_agent_model_pin`: never
    a hardcoded drive-lettered path). An agent definition with no genuine
    pin on either axis contributes no entry at all. On a key collision
    between the two legs (should not occur -- `coordinator:` is reserved
    to leg (b) and no plugin namespace is named `coordinator`) leg (b)
    wins, resolved last.

    `content_root`/`home` are injectable (default: real resolution via
    `read_content_root()` / `_home_dir()`) purely for test isolation --
    production callers never pass them.
    """
    if content_root is _UNSET:
        content_root = read_content_root()
    if home is _UNSET:
        home = _home_dir()

    if not content_root:
        return None, (
            "roster source MISSING ENTIRELY (path/install defect): the "
            "the content root is unresolved -- checked registry "
            "repos.content_root, <settings-home>/machine-local/.coordinator-content-root, "
            "${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root, and the installed "
            "plugin under ~/.claude/plugins/agent-coordinator. Source (b) "
            "coordinator/agents/*.md cannot be read without it."
        )

    try:
        scanned = _scan_agents_frontmatter(content_root)
    except _RosterError as exc:
        return None, exc.reason

    plugin_scanned = _scan_plugin_agents_frontmatter(home)

    # `_MODEL_ORDER`/`_EFFORT_ORDER` live on the sibling module -- function-
    # local import (not module-level) because that sibling module imports
    # `resolve_model_pins` back from THIS module; a module-level import
    # here would be circular. See this module's own docstring "COMPOSITION
    # WITH `enforce_agent_model_pin`" for the identical pattern already in
    # use at `check()`.
    from coordinator_core.hooks.enforce_agent_model_pin import (
        _EFFORT_ORDER,
        _MODEL_ORDER,
    )

    pins: Dict[str, Dict[str, str]] = {}
    for source in (plugin_scanned, scanned):
        for key, (fm, md_path) in source.items():
            entry: Dict[str, str] = {}
            model = _declared_model_value(fm, _MODEL_ORDER)
            if model is not None:
                entry["model"] = model
            effort = _declared_pin_value(fm.get("effort"), _EFFORT_ORDER)
            if effort is not None:
                entry["effort"] = effort
            if entry:
                sibling = fm.get("sonnet-sibling")
                if isinstance(sibling, str) and sibling.strip():
                    entry["sonnet-sibling"] = sibling.strip()
                entry["_source_path"] = md_path.as_posix()
                pins[key] = entry
    return pins, None


def scan_agent_definitions(
    *, content_root: Any = _UNSET, home: Any = _UNSET
) -> Dict[str, dict]:
    """Every readable agent definition's frontmatter, keyed by agent type
    (`coordinator:<name>` and `<plugin>:<stem>`). One walk of each source.

    Never raises: an unresolved content root or a missing agents directory
    contributes nothing from that source, so a caller reading one type's
    range sees `None` for it rather than a roster-load failure. On a key
    collision the `coordinator:` source wins.
    """
    if content_root is _UNSET:
        content_root = read_content_root()
    if home is _UNSET:
        home = _home_dir()

    definitions = {key: fm for key, (fm, _) in _scan_plugin_agents_frontmatter(home).items()}
    definitions.update(_coordinator_definitions(content_root))
    return definitions


def _coordinator_definitions(content_root: Optional[str]) -> Dict[str, dict]:
    if not content_root:
        return {}
    try:
        return {key: fm for key, (fm, _) in _scan_agents_frontmatter(content_root).items()}
    except _RosterError:
        return {}


class AgentDefinitionLookup:
    """Lazily parse agent definitions within one routing request."""

    def __init__(self, *, content_root: Any = _UNSET, home: Any = _UNSET) -> None:
        self._content_root = read_content_root() if content_root is _UNSET else content_root
        self._home = _home_dir() if home is _UNSET else home
        self._coordinator: Optional[Dict[str, dict]] = None
        self._plugin_paths: Optional[Dict[str, list[Path]]] = None
        self._definitions: Dict[str, Optional[dict]] = {}

    def get(self, agent_type: str) -> Optional[dict]:
        if agent_type not in self._definitions:
            self._definitions[agent_type] = self._read(agent_type)
        return self._definitions[agent_type]

    def _read(self, agent_type: str) -> Optional[dict]:
        if agent_type.startswith("coordinator:"):
            if self._coordinator is None:
                self._coordinator = _coordinator_definitions(self._content_root)
            if agent_type in self._coordinator:
                return self._coordinator[agent_type]
        if self._plugin_paths is None:
            self._plugin_paths = {}
            for key, path in _plugin_agent_pairs(self._home):
                self._plugin_paths.setdefault(key, []).append(path)
        # invariant: the exhaustive scan keeps the last readable mapping for a key.
        for path in reversed(self._plugin_paths.get(agent_type, ())):
            try:
                frontmatter = _frontmatter_of(path)
            except OSError:
                continue
            if frontmatter:
                return frontmatter
        return None


def agent_definition_frontmatter(
    agent_type: str, *, content_root: Any = _UNSET, home: Any = _UNSET
) -> Optional[dict]:
    """The frontmatter of `agent_type`'s definition, or `None` when none is
    readable (a harness built-in, an uninstalled plugin, an unresolved root)."""
    return scan_agent_definitions(content_root=content_root, home=home).get(agent_type)


def declared_model_pin(frontmatter: dict) -> Optional[str]:
    """The genuine `model:` pin in `frontmatter`, or `None` for an absent,
    `inherit` or unrankable value (the same rule `resolve_model_pins` applies)."""
    from coordinator_core.hooks.enforce_agent_model_pin import _MODEL_ORDER

    return _declared_model_value(frontmatter, _MODEL_ORDER)


def _directory_marketplace_candidates(plugins_root: Path, plugin: str, stem: str) -> "list[Path]":
    """Definition paths under a `source: directory` marketplace checkout that
    `known_marketplaces.json` registers for an installed `<plugin>@<marketplace>`; never raises."""
    found: "list[Path]" = []
    try:
        installed = json.loads((plugins_root / "installed_plugins.json").read_text(encoding="utf-8")).get("plugins")
        known = json.loads((plugins_root / "known_marketplaces.json").read_text(encoding="utf-8"))
        if not (isinstance(installed, dict) and isinstance(known, dict)):
            return found
        for key in installed:
            name, _, marketplace = str(key).partition("@")
            entry = known.get(marketplace)
            source = entry.get("source") if isinstance(entry, dict) else None
            location = entry.get("installLocation") if isinstance(entry, dict) else None
            if name != plugin or key == RETIRED_PLUGIN_KEY:
                continue
            if not isinstance(source, dict) or source.get("source") != "directory":
                continue
            if isinstance(location, str) and location:
                for root in _install_roots(str(key), location):
                    found += [root / "agents" / f"{stem}.md", root / "plugin" / "agents" / f"{stem}.md"]
    except (OSError, ValueError, AttributeError):
        pass
    return found


def _plugin_definition_candidates(plugins_root: Path, plugin: str, stem: str) -> "list[Path]":
    """Existing-or-not definition paths for one `<plugin>:<stem>`, in probe order:
    manifest `installPath` (+ `plugin/` nesting), cache, marketplaces, repo-style.
    Directory globs only, every pattern pinned to `plugin` and `stem`."""
    found: "list[Path]" = []
    manifest = plugins_root / "installed_plugins.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        section = data.get("plugins") if isinstance(data, dict) else None
    except (OSError, ValueError):
        section = None
    if isinstance(section, dict):
        for key, entries in section.items():
            if not (isinstance(key, str) and key.split("@", 1)[0] == plugin and isinstance(entries, list)):
                continue
            if key == RETIRED_PLUGIN_KEY:
                continue
            for entry in entries:
                install = entry.get("installPath") if isinstance(entry, dict) else None
                if isinstance(install, str) and install:
                    for root in _install_roots(key, install):
                        found += [root / "agents" / f"{stem}.md", root / "plugin" / "agents" / f"{stem}.md"]
    found += _directory_marketplace_candidates(plugins_root, plugin, stem)
    try:
        found += sorted((plugins_root / "cache").glob(f"*/{plugin}/*/agents/{stem}.md"), reverse=True)
        found += sorted((plugins_root / "marketplaces").glob(f"*/plugins/{plugin}/agents/{stem}.md"))
        found += [
            p
            for p in sorted(plugins_root.glob(f"*/{plugin}/agents/{stem}.md"))
            if p.relative_to(plugins_root).parts[0] not in _PLUGIN_ROSTER_EXCLUDED_TOP_DIRS
        ]
        found.append(plugins_root / plugin / "agents" / f"{stem}.md")
    except OSError:
        pass
    if plugin == "coordinator":
        retired = [
            plugins_root / "cache" / RETIRED_MARKET,
            plugins_root / "marketplaces" / RETIRED_MARKET,
            plugins_root / RETIRED_MARKET,
        ]
        found = [p for p in found if not any(p.is_relative_to(r) for r in retired)]
    return found


_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")


def _version_key(version: Optional[str]) -> "Optional[Tuple[int, ...]]":
    """Numeric dotted release key of `version` (`0.2.0` -> `(0, 2, 0)`); `None` for a hash or unparseable value."""
    match = _VERSION_RE.match(version.strip()) if isinstance(version, str) else None
    if not match:
        return None
    parts = [int(n) for n in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _definition_version(definition: Path, plugins_root: Path) -> Optional[str]:
    """Version of the plugin holding `definition`: its `.claude-plugin/plugin.json` `version`, else a
    `cache/<marketplace>/<plugin>/<version>/` directory name; `None` when neither names one."""
    root = definition.parent.parent
    for base in (root, root.parent):
        try:
            data = json.loads((base / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, str) and version.strip():
            return version.strip()
    if _is_cache_definition(definition, plugins_root):
        return root.name
    return None


def _is_cache_definition(definition: Path, plugins_root: Path) -> bool:
    try:
        definition.relative_to(plugins_root / "cache")
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class PluginAgentResolution:
    """One resolved `<plugin>:<stem>` definition.

    `path`/`model` as `plugin_agent_model`; `version` is the chosen plugin's version (or `None`);
    `superseded_path`/`superseded_version` name the older cache definition passed over for a newer
    source checkout (else `None`); `refresh_remedy` is the named refresh for that stale cache."""

    model: Optional[str]
    path: Optional[Path]
    version: Optional[str] = None
    superseded_path: Optional[Path] = None
    superseded_version: Optional[str] = None
    refresh_remedy: Optional[str] = None


def resolve_plugin_agent(agent_type: str, *, home: Any = _UNSET) -> PluginAgentResolution:
    """Resolve one `<plugin>:<stem>` agent type to its definition file, never a cache copy older than
    a readable source checkout (`installPath`, directory or git marketplace) of the same plugin.

    Versions come from each definition's `.claude-plugin/plugin.json` (a cache copy also from its
    version directory); only numeric dotted versions are compared. Reads definition files only,
    spawns nothing, never raises. A malformed type or an unresolved home gives an empty resolution."""
    if home is _UNSET:
        home = _home_dir()
    plugin, sep, stem = agent_type.partition(":")
    if not (home and sep and plugin and stem) or "/" in agent_type or "\\" in agent_type:
        return PluginAgentResolution(None, None)
    plugins_root = Path(home) / ".claude" / "plugins"
    readable: "list[Tuple[Path, str]]" = []
    for candidate in _plugin_definition_candidates(plugins_root, plugin, stem):
        try:
            readable.append((candidate, candidate.read_text(encoding="utf-8")))
        except OSError:
            continue
    if not readable:
        return PluginAgentResolution(None, plugins_root / plugin / "agents" / f"{stem}.md")
    chosen, text = readable[0]
    chosen_version = _definition_version(chosen, plugins_root)
    superseded: "Optional[Tuple[Path, Optional[str]]]" = None
    chosen_key = _version_key(chosen_version)
    if chosen_key is not None and _is_cache_definition(chosen, plugins_root):
        best_key = chosen_key
        for candidate, candidate_text in readable[1:]:
            if _is_cache_definition(candidate, plugins_root):
                continue
            version = _definition_version(candidate, plugins_root)
            key = _version_key(version)
            if key is not None and key > best_key:
                best_key = key
                superseded = superseded or (chosen, chosen_version)
                chosen, text, chosen_version = candidate, candidate_text, version
                chosen_key = key
    fm = _extract_frontmatter(text)
    model = declared_model_pin(fm) if fm else None
    if superseded is None:
        return PluginAgentResolution(model, chosen, chosen_version)
    remedy = (
        f"plugin cache {superseded[0]} (version {superseded[1]}) is older than source {chosen} "
        f"(version {chosen_version}); refresh the cache with `claude plugin update {plugin}`"
    )
    return PluginAgentResolution(model, chosen, chosen_version, superseded[0], superseded[1], remedy)


def persona_source_label(agent_type: Optional[str]) -> str:
    """`source <path>, version <v>` for an installed plugin persona, plus the stale-cache remedy when one
    was passed over; empty for a `coordinator:` content-root, malformed or unresolved type."""
    if not isinstance(agent_type, str) or ":" not in agent_type or agent_type.startswith("coordinator:"):
        return ""
    resolution = resolve_plugin_agent(agent_type)
    if resolution.path is None or not Path(resolution.path).is_file():
        return ""
    label = f"source {Path(resolution.path).as_posix()}, version {resolution.version or 'unknown'}"
    if resolution.refresh_remedy:
        label += f"; superseded stale cache: {resolution.refresh_remedy}"
    return label


def plugin_agent_model(
    agent_type: str, *, home: Any = _UNSET
) -> Tuple[Optional[str], Optional[Path]]:
    """`(model, path)` for one `<plugin>:<stem>` agent type: `path` is the one
    definition file read (or, when none exists, the canonical location looked
    for), `model` its genuine `model:` pin per `declared_model_pin` or `None`.
    A cache copy older than a readable source checkout is never the one chosen;
    `resolve_plugin_agent` also carries the version and the refresh remedy.

    Spawns nothing, never raises. A type without a `<plugin>:<stem>` shape or
    an unresolved home gives `(None, None)`.
    """
    resolution = resolve_plugin_agent(agent_type, home=home)
    return resolution.model, resolution.path


def plugin_qualified_candidates(stem: str, *, home: Any = _UNSET) -> "list[str]":
    """Every installed `<plugin>:<stem>` agent type whose definition stem is `stem`, sorted.

    Keys-only walk of the same four plugin layouts the roster reads (no frontmatter
    parse); a plugin cached at several versions yields one key. A `stem` carrying `:`
    or a path separator, or an unresolved home, gives `[]`. Never raises, spawns nothing.
    """
    if home is _UNSET:
        home = _home_dir()
    if not (home and stem) or ":" in stem or "/" in stem or "\\" in stem:
        return []
    suffix = f":{stem}"
    return sorted(key for key in _load_plugin_roster(home) if key.endswith(suffix))


def is_harness_builtin_type(agent_type: str) -> bool:
    """Whether `agent_type` is an Anthropic-owned harness built-in (`general-purpose`, `Explore`, ...)."""
    return agent_type in _HARNESS_BUILTIN_TYPES


def _has_override_marker(prompt_text: str) -> bool:
    for match in _OVERRIDE_MARKER_RE.finditer(prompt_text):
        reason = match.group(1)
        if reason and reason.strip():
            return True
    return False


def _unenumerated_deny_reason(subagent_type: str, name: Any) -> str:
    name_str = name.strip() if isinstance(name, str) and name.strip() else None
    named_clause = f"name={name_str!r}" if name_str else "no `name` given"
    return (
        f"AGENT DISPATCH BLOCKED: subagent_type={subagent_type!r} "
        f"({named_clause}) not on the enumerated roster. Add it to the policy map "
        f"and/or coordinator/agents/<type>.md."
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Evaluate the unenumerated-agent-type gate against a
    `PreToolUse(Agent)` payload.

    `subagent_type`/`name`/`prompt` are read from `tool_input` ONLY (see
    module docstring "INPUT TRUST"). An omitted `subagent_type` is the
    harness default `general-purpose`, not "out of scope" -- passing it
    through silently skipped the composed model legs, so an unnamed
    general-purpose dispatch inherited an Opus parent unrewritten.
    """
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}

    subagent_type = resolve_subagent_type(tool_input)

    # A top-level sizing-scout or planner (plan-author, roadmap-planner) dispatch is hand-rolled;
    # carried by this leg because it is the engine call DoE's PreToolUse(Agent) fan-in already makes.
    from coordinator_core.hooks.hand_dispatch_deny import hand_dispatch_deny

    scout = hand_dispatch_deny(payload, subagent_type)
    if scout is None:
        return _gate_legs(payload, tool_input, subagent_type)
    if scout.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
        return scout
    return _with_context(_gate_legs(payload, tool_input, subagent_type), scout)


def _with_context(result: Optional[Dict[str, Any]], carried: Dict[str, Any]) -> Dict[str, Any]:
    """`result` with the warn-level `carried` advisory's text kept: appended to an allow's own
    context, or returned alone when the later legs said nothing. A later deny stands as is."""
    if result is None:
        return carried
    hso = result.get("hookSpecificOutput")
    if not isinstance(hso, dict) or hso.get("permissionDecision") == "deny":
        return result
    text = carried.get("hookSpecificOutput", {}).get("additionalContext")
    if text:
        existing = hso.get("additionalContext")
        hso["additionalContext"] = f"{existing}\n{text}" if existing else text
    return result


def _gate_legs(
    payload: Dict[str, Any], tool_input: Dict[str, Any], subagent_type: str
) -> Optional[Dict[str, Any]]:
    """Override marker, roster, model-pin and opus legs."""
    prompt = tool_input.get("prompt")
    prompt_text = prompt if isinstance(prompt, str) else ""
    if prompt_text and _has_override_marker(prompt_text):
        return None

    roster, error_reason = resolve_roster()
    if roster is None:
        return apply_guard_level(
            GUARD_NAME, deny("PreToolUse", error_reason or "roster unresolved")
        )

    if subagent_type in roster:
        from coordinator_core.hooks.enforce_agent_model_pin import (
            check as _enforce_model_pin_check,
        )
        from coordinator_core.hooks.block_ungranted_opus_subagent import (
            check as _enforce_opus_gate_check,
        )

        pin_result = _enforce_model_pin_check(payload)
        if pin_result and pin_result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
            return pin_result

        opus_result = _enforce_opus_gate_check(payload)
        if opus_result:
            return opus_result

        return pin_result

    return apply_guard_level(
        GUARD_NAME,
        deny(
            "PreToolUse",
            _unenumerated_deny_reason(subagent_type, tool_input.get("name")),
        ),
    )


@register_op("hooks.block_unenumerated_agent_type")
def _handler(params: dict, repo_root=None) -> dict:
    """PreToolUse(Agent) op door onto `check()` above (W4-C8 arrival,
    docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C8). Same contract as
    every other single-guard `hooks.*` op in this package: `params` is the
    flat PreToolUse payload dict; returns the nested deny/advisory envelope
    `check()` built, or `no_advisory()` when it returns `None`.

    `check()`'s own FAIL-CLOSED-on-peer-repo-roster-failure contract
    (module docstring, "FAIL CLOSED") is preserved verbatim — this wrapper
    adds no additional try/except around the call, since `check()` never
    raises by its own documented contract (every roster-load failure and
    every downstream `enforce_agent_model_pin`/`block_ungranted_opus_
    subagent` composition already resolves to a returned envelope or
    `None`, not an exception).
    """
    params = payload_of(params)
    result = check(params)
    if result is None:
        return no_advisory()
    return result


def main() -> int:
    """Standalone stdin-JSON / stdout-JSON / exit-0 entrypoint, matching
    DoE's `block-dispatch-suite-invocation.py` calling convention -- see
    module docstring "Two entrypoints".
    """
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    envelope = check(payload)
    if envelope:
        sys.stdout.write(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")))
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
