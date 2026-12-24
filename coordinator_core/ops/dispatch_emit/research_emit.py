"""Research segments for the dispatch.emit research route: a shape result to ordered (pipeline, inputs).

`segments_for` turns a research.shape result into the ordered `(pipeline, PipelineInputs)` segments
the chain composer runs; `write_ask` writes the ask file the scouts read as `{{brief}}`;
`bind_context` names the caller's non-corpus context files in the brief every member reads;
`gate_notebooklm` binds the scope/scout halts and the strategy-driven worker fan-out onto the
notebooklm manifest, and `claims_output` names its sweep output for `research.close`'s `require_claims`.
Scout questions are slugged to [a-z0-9-] (at most 48 chars) because the scouts template names
`digest-{{item}}.md`.

`bind_repo_targets` fans a sizing's repo targets and repo seeds out to one keyed `repo` segment each (own scratch dir and
brief; a seed's brief carries the clone instruction) plus, from two refs, one `repo-compare` segment; `compare_output`
names that segment's deliverable. `bind_seed_briefs` gives each other seeded pipeline its own `seeds-<pipeline>` brief.

Negative-spec: loads and validates no manifest (`gate_notebooklm` only rewrites one it is handed), composes no script, resolves no content root; stats a
repo scout target and checks a local one against the probe allowlist, never running it; reads only the allowlist JSON
beside a content root it is handed; the only writes are ask.md and brief.md under the caller's scratch dir,
the per-segment `<key>/brief.md` and `repo-compare/brief.md` files `bind_repo_targets` writes there and the
`seeds-<pipeline>/brief.md` files `bind_seed_briefs` writes; a repo seed is cloned by its segment's scope stage, never here.

In a UE-declared repo (`ue_route_for`) the scouts' default target is the ue-addon route, the `web` pipeline is kept beside it and
a brief written here may name the web.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Mapping, Optional, Sequence

from coordinator_core.bounded_io import READ_DEADLINE_SECS as RUN_ID_SCAN_DEADLINE_SECS, run_bounded
from coordinator_core.ops import _research_contract as rc
from coordinator_core.ops import _research_trail
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import live_host_ask as _live_host
from coordinator_core.ops.dispatch_emit import pipeline_run as _pipeline_run
from coordinator_core.ops.dispatch_emit import ue_research_route as _ue_route
from coordinator_core.ops.dispatch_emit.pipeline_contract import (
    FAN_OUT_OVER, FanOut, HaltCount, Manifest, PipelineEmitRefused, PipelineInputs, ProbeCheck,
)

__all__ = ["bind_seed_briefs", "REPO_PIPELINE", "REPO_COMPARE_PIPELINE", "bind_repo_targets", "compare_output", "ASK_FILE", "BRIEF_FILE", "CORPUS_DEFAULT_LISTS", "LIST_KEY_SHAPES", "corpus_default_lists", "list_key_refusals", "MAX_SLUG_LEN", "multi_ask_preamble", "normalize_scout_questions", "notebook_slot_map", "notebooks_roster", "probe_allowlist", "probe_commands", "probe_checks_for", "host_os_key", "ask_digest", "run_id_for", "WEBSEARCH_BUDGET", "live_research_runs", "websearch_budget_warning", "bind_context", "bind_output_paths", "claims_output", "gate_notebooklm", "halt_legs", "scout_slugs", "segments_for", "write_ask", "research_block"]

ASK_FILE = "ask.md"
BRIEF_FILE = "brief.md"
_CONTEXT_HEADING = "## Context files"
_OUTPUT_PREFIX = "Output paths:"
NOTES_HEADING = "## Notes and constraints (not questions)"
COVERAGE_BINDING = (
    "Requirement coverage: the synthesis closes each row of the `## Requirement coverage` section, keeping "
    "its id and revision id, with `evidence: <path#anchor>` or `unresolved gap: <why>`."
)
_ROSTER_HEADING = "## Notebooks roster"
MAX_SLUG_LEN = 48
DIGEST_LEN = 6
SCRIPT_SUFFIX = ".workflow.mjs"
SUBMISSION_FILE = "submission.json"
HALTED_FILE = "halted.json"
#: WebSearch calls the research pipeline agents draw from, shared by every research run going at once.
WEBSEARCH_BUDGET = 200
#: A launched run whose submission record is older than this is taken to have ended.
LIVE_RUN_WINDOW_SECONDS = 6 * 60 * 60
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOPIC_FALLBACK = "question"
_ROSTER_LIST = "roster"
_QUESTIONS_LIST = "questions"
_NOTEBOOKS_LIST = "notebooks"
_NOTEBOOKLM_PIPELINE = "notebooklm"
REPO_PIPELINE = "repo"
REPO_COMPARE_PIPELINE = "repo-compare"

# The corpus scope templates fix these shapes: the repo scope defines exactly four chunks A-D
# (spanning every target, by the repos' architecture, not one per target) and assigns them to
# two Haiku scouts; the web scope defaults to four topics a-d; notebooklm defaults to one fresh
# notebook A (created by the pipeline via notebook_create/source_add/research_start). A caller's
# --list or --research-target overrides.
CORPUS_DEFAULT_LISTS: dict[str, dict[str, tuple[str, ...]]] = {
    "repo": {"chunks": ("A", "B", "C", "D"), "haiku_scouts": ("1", "2")},
    "web": {"topics": ("a", "b", "c", "d")},
    "notebooklm": {"notebooks": ("A",)},
}


_NOTEBOOK_LETTER_RE = re.compile(r"^[A-Z]$")
_MAX_NOTEBOOKS = 26

#: The keys each corpus scope template can key on. A list value outside these fans a member
#: out under a name the scope, mailboxes and rebuttals never use: its scout BLOCKs, or its
#: specialist's mailbox is never read (every rebuttal comes back `challenged: []`).
LIST_KEY_SHAPES: dict[str, dict[str, tuple[re.Pattern, str]]] = {
    "repo": {
        "chunks": (re.compile(r"^[A-D]$"), "the repo scope's chunk letters A-D"),
        "haiku_scouts": (re.compile(r"^[12]$"), "the repo scope's Haiku scout keys 1 and 2"),
    },
    "web": {"topics": (re.compile(r"^[a-z]$"), "the web scope's lowercase topic letters a, b, c, ...")},
    "notebooklm": {"notebooks": (_NOTEBOOK_LETTER_RE, "the notebooklm scope's uppercase notebook letters A-Z")},
}


def list_key_refusals(pipeline: str, lists: Mapping[str, Sequence[str]]) -> list[str]:
    """One refusal per list value the pipeline's scope template cannot key on."""
    out: list[str] = []
    for name, (pattern, meaning) in LIST_KEY_SHAPES.get(pipeline, {}).items():
        bad = [v for v in lists.get(name) or () if not pattern.fullmatch(str(v))]
        if bad:
            out.append(f"--list {name}={','.join(map(str, bad))}: values must be {meaning}")
    return out


def corpus_default_lists(pipeline: str, questions: Sequence[str] = ()) -> dict[str, tuple[str, ...]]:
    """`CORPUS_DEFAULT_LISTS[pipeline]`; notebooklm is seeded one uppercase notebook letter per research question.

    A sizing that names no notebook still fans out one notebook per question (at most 26). Web
    topics are never seeded from the question count: the scope stage cuts its own topic table, so
    the web default a-d is only a hint the scope may exceed.
    """
    lists = dict(CORPUS_DEFAULT_LISTS.get(pipeline, {}))
    if questions and pipeline == _NOTEBOOKLM_PIPELINE:
        lists[_NOTEBOOKS_LIST] = tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ"[: len(questions)])
    return lists


def ask_digest(root: Path, parts: Mapping[str, object]) -> str:
    """Six hex digits naming one research ask: the same `parts` under the same `root` digest alike."""
    blob = json.dumps({"root": root.resolve().as_posix(), **parts}, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:DIGEST_LEN]


_EMIT_FILES = frozenset({ASK_FILE, BRIEF_FILE})
_MAIL_DIR = "mail"


def _is_empty_em_mailbox(entry: Path) -> bool:
    """True when `entry` is the emit-time `mail/` dir holding only an empty `em.jsonl`."""
    from coordinator_core.ops.dispatch_emit.chatty import EM_MAILBOX

    try:
        children = list(entry.iterdir())
    except OSError:
        return False
    if not children:
        return True
    if len(children) != 1 or children[0].name != EM_MAILBOX or not children[0].is_file():
        return False
    try:
        return children[0].stat().st_size == 0
    except OSError:
        return False


def _run_dir_has_runtime_artifacts(run_dir: Path) -> bool:
    """True when `run_dir` holds any file or subdir beyond emit-time ask.md / brief.md / empty mail/em.jsonl."""
    if not run_dir.is_dir():
        return False
    try:
        entries = list(run_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.is_dir():
            if entry.name == _MAIL_DIR:
                if not _is_empty_em_mailbox(entry):
                    return True
                continue
            try:
                children = list(entry.iterdir())
            except OSError:
                return True
            if not children or any(c.is_dir() or c.name != BRIEF_FILE for c in children):
                return True
        elif entry.name not in _EMIT_FILES:
            return True
    return False


def _run_id_used(root: Path, base: Path, run_id: str) -> bool:
    """True when `run_id` has already launched, produced runtime scratch artifacts, or closed a trail."""
    run_dir = base / run_id
    if (run_dir / SUBMISSION_FILE).exists() or (run_dir / HALTED_FILE).exists():
        return True
    if _pipeline_run.state_fired(root, run_id):
        return True
    if _run_dir_has_runtime_artifacts(run_dir):
        return True
    if safe_id(run_id) and _research_trail.locate_trail(root, run_id) is not None:
        return True
    return False


# Process-local sequence: keeps two fallback mints distinct inside one clock tick.
_FALLBACK_SEQ = itertools.count()


def run_id_for(root: Path, run_dir_root: str, prefix: str, digest: str, now: str) -> str:
    """The run id for the ask `digest`: the newest unlaunched, unclosed script already emitted for it, else a fresh id.

    A re-emit of one ask reuses its script's run id only while the run is still unlaunched and
    unclosed, so it rewrites that script instead of writing a sibling. Once a run has launched
    (`submission.json`, `halted.json`, or any runtime scratch artifact beyond emit-time briefs)
    or closed (a `trail.yaml` under `docs/research/`), reusing its id would overwrite the prior
    run's scratch dir and collide in `research.close` instead of filing under `-v2`, so a fresh
    id is minted.
    """
    base = root / run_dir_root

    def scan() -> str:
        tail = f"-{digest}{SCRIPT_SUFFIX}"
        found: list[tuple[float, str]] = []
        try:
            with os.scandir(base) as it:
                for entry in it:
                    if not (entry.name.startswith(prefix) and entry.name.endswith(tail)):
                        continue
                    try:
                        found.append((entry.stat().st_mtime, entry.name))
                    except OSError:
                        continue
        except OSError:
            pass
        found.sort(reverse=True)
        for _, name in found:
            run_id = name[: -len(SCRIPT_SUFFIX)]
            if not _run_id_used(root, base, run_id):
                return run_id
        fresh, bump = f"{prefix}{now}-{digest}", 0
        while (base / f"{fresh}{SCRIPT_SUFFIX}").exists() or _run_id_used(root, base, fresh):
            bump += 1
            fresh = f"{prefix}{now}{bump}-{digest}"
        return fresh

    stalled = run_bounded(f"research-run-id:{base}", scan, deadline=RUN_ID_SCAN_DEADLINE_SECS, default="")
    if stalled:
        return stalled
    return f"{prefix}{now}{time.time_ns()}{os.getpid():08d}{next(_FALLBACK_SEQ):06d}-{digest}"


def live_research_runs(root: Path, run_dir_root: str, prefix: str, own_id: str, now: float) -> list[str]:
    """Run ids of other research runs still working: launched (`submission.json`), not halted, recent.

    One directory listing plus a stat per `prefix` run dir; no spawn.
    """
    base = root / run_dir_root
    live: list[tuple[float, str]] = []
    try:
        entries = [e for e in base.iterdir() if e.name.startswith(prefix) and e.name != own_id]
        for entry in entries:
            try:
                age = now - (entry / SUBMISSION_FILE).stat().st_mtime
            except OSError:
                continue
            if age <= LIVE_RUN_WINDOW_SECONDS and not (entry / HALTED_FILE).exists():
                live.append((age, entry.name))
    except OSError:
        return []
    return [name for _, name in sorted(live)]


def websearch_budget_warning(live_runs: Sequence[str]) -> str:
    """The advisory naming the shared WebSearch budget and the live run ids; empty when none are live."""
    if not live_runs:
        return ""
    return (
        f"WebSearch budget is shared: research agents draw on one pool of about {WEBSEARCH_BUDGET} calls, "
        f"and {len(live_runs)} other research run(s) are live ({', '.join(live_runs)}); "
        "this run and they may exhaust it before their search work finishes."
    )


def _slug(text: str) -> str:
    """Slug of `text`, cut at the last `-` within MAX_SLUG_LEN; a single longer word hard-cuts."""
    slug = _NON_SLUG_RE.sub("-", text.lower()).strip("-")
    if len(slug) > MAX_SLUG_LEN:
        cut = slug.rfind("-", 0, MAX_SLUG_LEN + 1)
        slug = slug[:cut] if cut > 0 else slug[:MAX_SLUG_LEN]
    return slug.strip("-")


_GIVEN_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def given_slug_refusal(value: object) -> str:
    """The reason an EM-named topic slug is unusable, or "" when it is lowercase [a-z0-9] words joined by single `-` within MAX_SLUG_LEN (same shape the CLI enforces)."""
    if not isinstance(value, str) or not _GIVEN_SLUG_RE.fullmatch(value) or len(value) > MAX_SLUG_LEN:
        return f"topic_slug must be [a-z0-9-] and at most {MAX_SLUG_LEN} characters"
    return ""


def topic_slug(ask: str = "", sizing_rel: str = "") -> str:
    """The run's `research.close` topic: the sizing's stem without its date, else the ask's slug."""
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", Path(sizing_rel).stem) if sizing_rel else ""
    return _slug(stem or ask) or _TOPIC_FALLBACK


_PROBE_ARG_RE = re.compile(rc.PROBE_ARG_PATTERN)


class _MalformedCliProbe(ValueError):
    """A CLI probe entry missing its tool, verb ref or a non-empty list of safe verbs."""


def _probe_takes(entry: Mapping) -> "bool | tuple[str, ...]":
    """One allowlist entry's value: a bool (takes an arg), or for a CLI probe its non-empty verb tuple; _MalformedCliProbe when a CLI entry is malformed."""
    is_cli = (entry.get(rc.PROBE_CLASS_KEY) == rc.PROBE_CLI_CLASS
              or rc.PROBE_TOOL_KEY in entry or rc.PROBE_VERBS_KEY in entry)
    if not is_cli:
        return entry.get("ref") != rc.PROBE_NO_REF
    tool, verbs = entry.get(rc.PROBE_TOOL_KEY), entry.get(rc.PROBE_VERBS_KEY)
    if not (entry.get(rc.PROBE_CLASS_KEY) == rc.PROBE_CLI_CLASS
            and isinstance(tool, str) and tool.strip()
            and isinstance(verbs, Mapping) and verbs
            and all(isinstance(k, str) and _PROBE_ARG_RE.fullmatch(k)
                    and isinstance(q, str) and q.strip() for k, q in verbs.items())):
        raise _MalformedCliProbe(
            f"CLI probe {entry.get('id')!r} needs class {rc.PROBE_CLI_CLASS!r}, a {rc.PROBE_TOOL_KEY} and a non-empty {rc.PROBE_VERBS_KEY} map of {rc.PROBE_ARG_PATTERN} verbs to questions"
        )
    return tuple(verbs)


def probe_allowlist(content_root: Path) -> dict[str, "bool | tuple[str, ...]"]:
    """DoE's probe allowlist as `{probe id: takes an arg, or a CLI probe's verb tuple}`, read from `<content_root>/contract/scouts-ask-fragment.json`.

    A probe whose `ref` is `PROBE_NO_REF` takes no arg. A CLI probe (an entry with `tool`/`verbs`)
    maps to its verb tuple instead of a bool. Raises one PipelineEmitRefused naming the
    file when it is missing, not JSON, or its `probe_allowlist` is absent or malformed, a malformed
    CLI entry included (an empty list is valid and refuses every local target). Runs no probe.
    """
    path = Path(content_root) / rc.SCOUTS_ASK_FRAGMENT
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))[rc.PROBE_ALLOWLIST_KEY]
        return {e["id"]: _probe_takes(e) for e in entries}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        detail = str(err) if isinstance(err, _MalformedCliProbe) else type(err).__name__
        raise PipelineEmitRefused([f"{path.as_posix()} has no readable {rc.PROBE_ALLOWLIST_KEY} ({detail})"]) from err


def probe_commands(content_root: Path) -> dict[str, Mapping[str, str]]:
    """`{probe id: {host OS key: command text}}` from the allowlist file; `{}` when it cannot be read (`probe_allowlist` refuses that). Runs nothing."""
    path = Path(content_root) / rc.SCOUTS_ASK_FRAGMENT
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))[rc.PROBE_ALLOWLIST_KEY]
        return {e["id"]: dict(e.get(rc.PROBE_COMMANDS_KEY) or {}) for e in entries}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def host_os_key(platform: str | None = None) -> str:
    """The allowlist's OS key (`macOS`, `Windows`, `Linux`) for a `sys.platform` value, this host's by default."""
    return rc.HOST_OS_KEYS.get(sys.platform if platform is None else platform, rc.HOST_OS_DEFAULT)


def _probe_command(commands: Mapping[str, Mapping[str, str]], ref: str, os_key: str) -> str:
    """The allowlist command text for local `ref` (`<probe>[:<arg>]`) under `os_key`, `{ref}` filled; a note when none is listed. Text only."""
    probe, _, arg = ref.partition(rc.TARGET_ENTRY_SEP)
    text = (commands.get(probe) or {}).get(os_key)
    return text.replace(rc.PROBE_REF_TOKEN, arg) if text else f"(no {os_key} command listed for probe {probe})"


def probe_checks_for(
    questions: Sequence[rc.ScoutQuestion],
    explicit_needs: Sequence[Mapping[str, str]],
    mode: str,
    commands: Mapping[str, Mapping[str, str]],
    os_key: str,
) -> tuple[ProbeCheck, ...]:
    """One `ProbeCheck` per item of the scouts `probes` list, in `segments_for`'s order.

    A local ref is required when its entry said `need: required`, optional when it said `optional`; with
    no `need`, required when the question has no target but local ones (nothing else can answer it). Combine
    mode has one check for every local question: required when any of its refs is.
    """
    slugs = scout_slugs(questions) if questions else []
    local: list[tuple[str, rc.ScoutQuestion, list[tuple[str, str]]]] = []
    for slug, question, given in zip(slugs, questions, explicit_needs, strict=True):
        refs = [t["ref"] for t in question["targets"] if t["target"] == "local"]
        if not refs:
            continue
        alone = all(t["target"] == "local" for t in question["targets"])
        local.append((slug, question, [(r, given.get(r) or ("required" if alone else "optional")) for r in refs]))

    def check(slug: str, group: list[tuple[rc.ScoutQuestion, list[tuple[str, str]]]]) -> ProbeCheck:
        pairs = [p for _, refs in group for p in refs]
        refs = tuple(dict.fromkeys(r for r, _ in pairs))
        return ProbeCheck(
            slug=slug,
            need="required" if any(n == "required" for _, n in pairs) else "optional",
            refs=refs,
            commands=tuple(_probe_command(commands, r, os_key) for r in refs),
            questions=tuple(q["text"].strip() for q, _ in group),
        )

    if mode == "combine":
        return (check(rc.COMBINED_SCOUT_ITEM, [(q, refs) for _, q, refs in local]),) if local else ()
    return tuple(check(slug, [(q, refs)]) for slug, q, refs in local)


def ue_route_for(root: Path) -> Optional[dict]:
    """The ue-addon `{agent_type, source}` route when `root` is a UE-declared repo, else None.

    Raises PipelineEmitRefused when the repo is UE but the route cannot resolve: research never
    falls back to the web there.
    """
    route, refusal = ue_route_state(root)
    if refusal:
        raise PipelineEmitRefused([_unroutable_text(refusal)])
    return route


def ue_route_state(root: Path) -> tuple[Optional[dict], Optional[str]]:
    """`(route, refusal)` for `root`: `(None, None)` for a non-UE repo, `(route, None)` when UE research routes,
    `(None, reason)` when the repo is UE and the route cannot resolve. Never raises; never a web fallback."""
    route = _ue_route.route_for(root)
    return (None, route) if isinstance(route, str) else (route, None)


def _unroutable_text(refusal: str) -> str:
    return f"{refusal}; {rc.UE_SKIP_REMEDY}"


def _split_entry(entry: object) -> tuple[object, object]:
    """A target entry as (target, ref): a mapping `{target, ref}`, or the string `web | repo:<ref> | local:<probe>[:<arg>]`."""
    if isinstance(entry, Mapping):
        return entry.get("target") or rc.DEFAULT_SCOUT_TARGET, entry.get("ref") or ""
    if isinstance(entry, str):
        source, _, ref = entry.partition(rc.TARGET_ENTRY_SEP)
        return source, ref
    return None, None


class _ProbeDefect(str):
    """A refusal reason for a local probe ref the allowlist rejects: the target is dropped, not the run."""


def _local_ref_refusal(ref: str, allowlist: Mapping[str, "bool | tuple[str, ...]"] | None) -> str:
    if allowlist is None:
        return "local target cannot be checked: no probe allowlist is loaded"
    probe, sep, arg = ref.partition(rc.TARGET_ENTRY_SEP)
    if probe not in allowlist:
        return f"local probe {probe!r} is not in the probe allowlist ({', '.join(sorted(allowlist)) or 'empty'})"
    takes = allowlist[probe]
    if not takes:
        return f"local probe {probe!r} takes no arg" if sep else ""
    if not sep or not arg:
        return f"local probe {probe!r} needs an arg after '{rc.TARGET_ENTRY_SEP}'"
    if isinstance(takes, tuple):
        return "" if arg in takes else f"local probe {probe!r} verb {arg!r} is not allowed; allowed verbs: {', '.join(takes)}"
    if not _PROBE_ARG_RE.fullmatch(arg):
        return f"local probe arg {arg!r} must match {rc.PROBE_ARG_PATTERN}"
    return ""


def _normalize_target(
    root: Path,
    entry: object,
    allowlist: Mapping[str, bool] | None,
    ue: Optional[Mapping] = None,
    ue_unroutable: bool = False,
) -> tuple[rc.ScoutTarget | None, str]:
    """One target entry as a `ScoutTarget` and "", or None and the refusal.

    A web target stays web in a UE repo; the UE target is refused without `ue` or `ue_unroutable`.
    """
    target, ref = _split_entry(entry)
    if not isinstance(target, str) or not isinstance(ref, str):
        return None, "target entry must be a string or a {target, ref} mapping"
    if target not in rc.SCOUT_TARGETS:
        return None, f"target {target!r} is not one of {', '.join(rc.SCOUT_TARGETS)}"
    if target == rc.UE_SOURCE and not (ue or ue_unroutable):
        return None, f"target {target!r} is only admitted in a UE-declared repo"
    if target in ("web", rc.UE_SOURCE):
        if ref:
            return None, f"a {target} target takes no ref"
        return {"target": target, "ref": ""}, ""
    if target == "repo":
        path = Path(ref) if ref and Path(ref).is_absolute() else root / ref
        if not ref.strip() or not path.exists():
            return None, f"repo ref {ref!r} is not an existing file or directory"
        try:
            ref = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            ref = path.resolve().as_posix()
        return {"target": target, "ref": ref}, ""
    reason = _local_ref_refusal(ref, allowlist)
    return (None, _ProbeDefect(reason)) if reason else ({"target": target, "ref": ref}, "")


def normalize_scout_questions(
    root: Path,
    questions: Sequence[str | Mapping],
    allowlist: Mapping[str, bool] | None = None,
    skipped: list[rc.SkippedTarget] | None = None,
    explicit_needs: list[dict[str, str]] | None = None,
    no_ue: Collection[str] = (),
) -> list[rc.ScoutQuestion]:
    """Each question as a `ScoutQuestion`: a str is one web target; a mapping is validated.

    Given `explicit_needs`, one dict per returned question is appended to it: each local ref of that question
    whose entry named a `need` maps to it (see `probe_checks_for`).

    A live-host question (`live_host_ask.is_live_host_text`) never gets the UE target and keeps only its valid local targets; with none it is skipped (target `live-host`) and, when no question remains, the call refuses naming the build-route remedy.

    A question whose text is in `no_ue` (a revision's, on a local-only run) never gets the default UE target.

    In a UE repo a bare question's default target is the UE target when its text is an Unreal topic or empty; an explicit web target stays and the UE target is placed ahead of it.

    In a UE repo whose route cannot resolve (`ue_route_state`) each UE target (a bare question's, or an
    explicit `unreal` one) is dropped and appended to `skipped` (question number, target, reason, remedy),
    a question left with no target going whole; the call refuses when a UE target has `need: required`
    or no routable target remains. A local target the allowlist rejects (unknown probe, disallowed verb or
    arg, missing arg) is dropped the same way with its own remedy; `need: required` refuses. A target's `need` is validated and never kept in the result (a local one is reported through `explicit_needs`).

    A mapping carries `text` and either the single `target`/`ref` or a `targets` list (not both),
    each entry `web | repo:<ref> | local:<probe>[:<arg>]` or `{target, ref}`. A repo ref must exist
    (absolute, else under `root`) and is stored repo-relative POSIX when under `root`, else absolute
    POSIX. A local ref is `<probe>[:<arg>]`, checked against `allowlist` (probe id -> takes an arg;
    any local target is refused when None) and never stat'd or run. A duplicate target within one
    question is refused. Raises one PipelineEmitRefused naming every bad "scout question <n>".
    """
    out: list[rc.ScoutQuestion] = []
    reasons: list[str] = []
    route, route_defect = ue_route_state(root)
    pending: list[rc.SkippedTarget] = []
    for index, raw in enumerate(questions):
        label = f"scout question {index + 1}"
        qtext = raw if isinstance(raw, str) else raw.get("text") if isinstance(raw, Mapping) else None
        qstr = qtext if isinstance(qtext, str) else ""
        ue, unroutable = (None, None) if qstr in no_ue else (route, route_defect)
        live = _live_host.is_live_host_text(qstr)
        ue_q = not live and (not qstr.strip() or _ue_route.topic_is_ue(qstr))
        default_target = rc.UE_SOURCE if (ue or unroutable) and ue_q else rc.DEFAULT_SCOUT_TARGET
        if isinstance(raw, str):
            if live:
                pending.append(_skipped(index, _live_host.LIVE_HOST_TARGET, _live_host.LIVE_HOST_REASON, _live_host.LIVE_HOST_REMEDY))
            elif unroutable and ue_q:
                pending.append(_skipped(index, rc.UE_SOURCE, unroutable))
            else:
                out.append({"text": raw, "targets": [{"target": default_target, "ref": ""}]})
                if explicit_needs is not None:
                    explicit_needs.append({})
            continue
        if not isinstance(raw, Mapping):
            reasons.append(f"{label} must be a string or a mapping")
            continue
        text = raw.get("text")
        if not isinstance(text, str):
            reasons.append(f"{label} has no text")
            continue
        if "targets" in raw and ("target" in raw or "ref" in raw):
            reasons.append(f"{label} gives both target/ref and targets; use one")
            continue
        entries = raw["targets"] if "targets" in raw else [
            {"target": raw.get("target"), "ref": raw.get("ref"), rc.QUESTION_TARGET_NEED_KEY: raw.get(rc.QUESTION_TARGET_NEED_KEY)}
        ]
        if not isinstance(entries, (list, tuple)) or not entries:
            reasons.append(f"{label} targets must be a non-empty list")
            continue
        targets: list[rc.ScoutTarget] = []
        needs: list[object] = []
        local_needs: dict[str, str] = {}
        bad = False
        dropped = False
        for entry in entries:
            need = entry.get(rc.QUESTION_TARGET_NEED_KEY) if isinstance(entry, Mapping) else None
            if need is not None and need not in rc.TARGET_NEEDS:
                reasons.append(f"{label} need {need!r} is not one of {', '.join(rc.TARGET_NEEDS)}")
                bad = True
                continue
            normal, reason = _normalize_target(root, entry, allowlist, ue, bool(unroutable))
            if isinstance(reason, _ProbeDefect):
                if need == "required":
                    reasons.append(f"{label} requires a local probe that cannot run: {reason}")
                    bad = True
                else:
                    pending.append(_skipped(index, "local", str(reason), rc.PROBE_SKIP_REMEDY))
                    dropped = True
            elif normal is None:
                reasons.append(f"{label} {reason}")
                bad = True
            elif normal in targets:
                reasons.append(f"{label} repeats target {normal['target']}" + (f" {normal['ref']!r}" if normal["ref"] else ""))
                bad = True
            else:
                targets.append(normal)
                needs.append(need)
                if normal["target"] == "local" and need is not None:
                    local_needs[normal["ref"]] = need
        if bad:
            continue
        if (ue or unroutable) and ue_q and targets and not any(t["target"] == rc.UE_SOURCE for t in targets) and any(
            t["target"] == rc.DEFAULT_SCOUT_TARGET for t in targets
        ):
            targets.insert(0, {"target": rc.UE_SOURCE, "ref": ""})
        if dropped and not targets:
            continue
        if live:
            targets = [t for t in targets if t["target"] == "local"]
            if not targets:
                pending.append(_skipped(index, _live_host.LIVE_HOST_TARGET, _live_host.LIVE_HOST_REASON, _live_host.LIVE_HOST_REMEDY))
                continue
        if unroutable and any(t["target"] == rc.UE_SOURCE for t in targets):
            if any(t["target"] == rc.UE_SOURCE and n == "required" for t, n in zip(targets, needs)):
                reasons.append(f"{label} requires the UE target: {_unroutable_text(unroutable)}")
                continue
            pending.append(_skipped(index, rc.UE_SOURCE, unroutable))
            targets = [t for t in targets if t["target"] != rc.UE_SOURCE]
            if not targets:
                continue
        out.append({"text": text, "targets": targets})
        if explicit_needs is not None:
            explicit_needs.append(local_needs)
    if not reasons and not out:
        if route_defect:
            reasons.append(_unroutable_text(route_defect))
            reasons.extend(f"scout question {p['question']} {p['reason']}; {p['remedy']}" for p in pending if p["target"] == _live_host.LIVE_HOST_TARGET)
        elif pending:
            reasons.extend(f"scout question {p['question']} {p['reason']}; {p['remedy']}" for p in pending)
    if reasons:
        raise PipelineEmitRefused(reasons)
    if skipped is not None:
        skipped.extend(pending)
    return out


def _skipped(index: int, target: str, reason: str, remedy: str = rc.UE_SKIP_REMEDY) -> rc.SkippedTarget:
    return {"question": index + 1, "target": target, "reason": reason, "remedy": remedy}


def not_researched_block(skipped: Sequence[rc.SkippedTarget], questions: Sequence[str | Mapping]) -> str:
    """A `## Not researched` section naming each skipped question (by its text in `questions`) and why; "" when none."""
    lines = []
    for item in skipped:
        raw = questions[item["question"] - 1]
        text = (raw if isinstance(raw, str) else str(raw.get("text") or "")).strip()
        leg = {rc.UE_SOURCE: "UE leg", _live_host.LIVE_HOST_TARGET: "live host"}.get(item["target"], "local probe")
        lines.append(f"- {text} (not researched: {leg} skipped: {item['reason']})")
    return "## Not researched\n\n" + "\n".join(lines) + "\n" if lines else ""


def multi_ask_preamble(questions: Sequence[rc.ScoutQuestion | str]) -> str:
    """`Research questions:` and a numbered list of every question's text."""
    texts = [q if isinstance(q, str) else q["text"] for q in questions]
    return "Research questions:\n\n" + "\n".join(f"{n}. {t.strip()}" for n, t in enumerate(texts, 1))


def _target_lines(question: rc.ScoutQuestion) -> list[str]:
    """One `Target:` line per target in list order; none for a question whose targets are exactly [web]."""
    targets = question["targets"]
    if all(t["target"] == rc.DEFAULT_SCOUT_TARGET for t in targets):
        return []
    return [
        f"{rc.TARGET_LINE_PREFIX}{t['target']}" + (f" `{t['ref']}`" if t["ref"] else "")
        for t in targets
    ]


def scout_slugs(questions: Sequence[str | rc.ScoutQuestion]) -> list[str]:
    """The [a-z0-9-] slug of each question, in order.

    Refuses more than MAX_SCOUT_QUESTIONS, a question with no slug-able character, and two
    questions that slug alike.
    """
    reasons: list[str] = []
    if len(questions) > rc.MAX_SCOUT_QUESTIONS:
        reasons.append(f"{len(questions)} scout questions given; at most {rc.MAX_SCOUT_QUESTIONS} are allowed")
    slugs: list[str] = []
    for index, question in enumerate(questions):
        text = question.get("text") if isinstance(question, Mapping) else question
        slug = _slug(text) if isinstance(text, str) else ""
        if not slug:
            reasons.append(f"scout question {index + 1} has no letter or digit to slug")
        elif slug in slugs:
            reasons.append(f"scout question {index + 1} slugs to {slug!r}, which an earlier question already took")
        slugs.append(slug)
    if reasons:
        raise PipelineEmitRefused(reasons)
    return slugs


def research_block(research: Mapping | None) -> str:
    """The `## Research` section naming a sizing's depth and repo targets; "" when it has neither."""
    if not research:
        return ""
    lines = []
    if research.get("depth"):
        lines.append(f"depth: {research['depth']}\n")
    for t in research.get("targets") or ():
        if isinstance(t, Mapping) and t.get("source") == REPO_PIPELINE and t.get("ref"):
            lines.append(f"repo target: {t['ref']}\n")
    return "## Research\n\n" + "".join(lines) if lines else ""


def notes_block(notes: Sequence[Mapping[str, str]]) -> str:
    """A `## Notes and constraints (not questions)` section, one `### <id> (<kind>)` entry per row in order,
    each `text` verbatim; "" when there is none."""
    if not notes:
        return ""
    entries = "\n\n".join(f"### {n['id']} ({n['kind']})\n\n{n['text']}" for n in notes)
    return f"{NOTES_HEADING}\n\n{entries}\n"


def bind_notes(root: Path, scratch_rel: str, brief_rel: str, notes: Sequence[Mapping[str, str]]) -> str:
    """Write `<scratch>/brief.md` pointing at `brief_rel` and carrying `notes_block`; return its path.

    `brief_rel` is never edited.
    """
    rel = f"{scratch_rel.rstrip('/')}/{BRIEF_FILE}"
    (root / rel).write_text(
        f"The brief is `{brief_rel}`; read it first.\n\n{notes_block(notes)}", encoding="utf-8", newline="\n"
    )
    return rel


def write_ask(
    root: Path,
    scratch_rel: str,
    ask: str,
    questions: Sequence[str | Mapping] = (),
    mode: str = rc.DEFAULT_SCOUT_MODE,
    allowlist: Mapping[str, bool] | None = None,
    research: Mapping | None = None,
    intent: str = "",
    not_researched: str = "",
    coverage: str = "",
    notes: Sequence[Mapping[str, str]] = (),
    no_ue: Collection[str] = (),
) -> str:
    """Write `<root>/<scratch_rel>/ask.md` and return `<scratch_rel>/ask.md` (POSIX).

    `notes` (non-question requirement rows) follow the questions as `notes_block`. A non-blank
    `coverage` (`research_requirement_map.coverage_block`) is appended after them, before
    `not_researched`. `no_ue` is passed to `normalize_scout_questions`. A non-blank `not_researched` (`not_researched_block`) is
    appended as the file's last section.

    A non-blank `intent` (the slice sizing's own) replaces `ask`, so the file carries the slice's
    intent and questions, never a parent run's ask.

    Given `research` (a sizing's research block), a `## Research` section follows the ask: the depth
    and one `repo target:` line per repo target, ref verbatim, so a repo scope stage that reads only
    this file still sees what to study (`research_block`).

    No questions: the file is the ask verbatim. Otherwise the ask, then (two or more questions)
    `multi_ask_preamble`, then sections. Split: each question under a `## <slug>` heading, the
    section a scout finds by its `{{item}}`. Combine: one `## question` section, numbered. A question
    with a repo or local target has one `Target:` line per target before its text (combine: the first
    on the number line, the rest indented). Refuses an empty ask, an unknown mode, or questions
    `normalize_scout_questions` (given `allowlist`)/`scout_slugs` refuse.
    """
    if isinstance(intent, str) and intent.strip():
        ask = intent.strip()
    if not isinstance(ask, str) or not ask.strip():
        raise PipelineEmitRefused(["the ask is empty"])
    if mode not in rc.SCOUT_MODES:
        raise PipelineEmitRefused([f"scout mode {mode!r} is not one of {', '.join(rc.SCOUT_MODES)}"])
    normalized = normalize_scout_questions(root, questions, allowlist, no_ue=no_ue)
    slugs = scout_slugs(normalized)
    block = research_block(research)
    text = ask.rstrip("\n") + "\n\n" + block if block else ask
    if slugs:
        head = ask.rstrip("\n") + ("\n\n" + block.rstrip("\n") if block else "")
        if len(normalized) >= 2:
            head += "\n\n" + multi_ask_preamble(normalized)
        if mode == "combine":
            items = []
            for n, q in enumerate(normalized, 1):
                lines = _target_lines(q) + [q["text"].strip()]
                items.append(f"{n}. " + "\n   ".join(lines))
            text = head + f"\n\n## {rc.COMBINED_SCOUT_ITEM}\n\n" + "\n".join(items) + "\n"
        else:
            sections = []
            for slug, q in zip(slugs, normalized):
                lines = _target_lines(q)
                sections.append(f"\n\n## {slug}\n\n" + "".join(f"{line}\n" for line in lines) + ("\n" if lines else "") + q["text"].strip())
            text = head + "".join(sections) + "\n"
    if notes:
        text = text.rstrip("\n") + "\n\n" + notes_block(notes)
    if coverage:
        text = text.rstrip("\n") + "\n\n" + coverage.rstrip("\n") + "\n"
    if not_researched:
        text = text.rstrip("\n") + "\n\n" + not_researched
    rel = f"{scratch_rel.rstrip('/')}/{ASK_FILE}"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return rel


def bind_context(root: Path, scratch_rel: str, brief_rel: str, context: Sequence[str]) -> str:
    """Name `context` files in the brief; return the brief path members read.

    The ask file gains a `## Context files` section in place. Any other brief (a sizing) is never
    edited: `<scratch>/brief.md` points at it and carries the section, and that path is returned.
    A file under the run's scratch dir or `<root>/scratch/` is written absolute, as is one outside
    `root`; any other file under `root` is written repo-relative. Refuses a file that is missing.
    """
    if not context:
        return brief_rel
    names, missing = [], []
    for raw in context:
        path = Path(raw) if Path(raw).is_absolute() else root / raw
        if not path.is_file():
            # Members read the path later, so a pipe or `<(...)` is gone by then.
            missing.append(f"context file {raw} does not exist; --context takes a saved file path, not a pipe")
            continue
        resolved = path.resolve()
        try:
            rel_name = resolved.relative_to(root.resolve())
        except ValueError:
            names.append(resolved.as_posix())
            continue
        scratch = rel_name.parts[:1] == ("scratch",) or (root / scratch_rel).resolve() in resolved.parents
        names.append((root.absolute() / rel_name if scratch else rel_name).as_posix())
    if missing:
        raise PipelineEmitRefused(missing)
    section = (
        f"{_CONTEXT_HEADING}\n\nRead each before you start; they are sources outside every corpus.\n\n"
        + "".join(f"- `{name}`\n" for name in names)
    )
    ask_rel = f"{scratch_rel.rstrip('/')}/{ASK_FILE}"
    if brief_rel == ask_rel:
        target = root / ask_rel
        text = target.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + section
        target.write_text(text, encoding="utf-8", newline="\n")
        return brief_rel
    rel = f"{scratch_rel.rstrip('/')}/{BRIEF_FILE}"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"The brief is `{brief_rel}`; read it first.\n\n{section}", encoding="utf-8", newline="\n")
    return rel


def bind_coverage(root: Path, scratch_rel: str, brief_rel: str, coverage: str) -> str:
    """Put the `## Requirement coverage` block in the brief members read; return its path.

    An ask or brief file under `scratch_rel` gains the block in place; any other brief (a sizing)
    is never edited: `<scratch>/brief.md` points at it and carries the block. A blank `coverage`
    changes nothing."""
    if not coverage:
        return brief_rel
    base = scratch_rel.rstrip("/")
    own = {f"{base}/{ASK_FILE}", f"{base}/{BRIEF_FILE}"}
    rel = brief_rel if brief_rel in own else f"{base}/{BRIEF_FILE}"
    target = root / rel
    head = target.read_text(encoding="utf-8").rstrip("\n") if brief_rel in own else f"The brief is `{brief_rel}`; read it first."
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(head + "\n\n" + coverage.rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    return rel


def bind_output_paths(
    root: Path, scratch_rel: str, brief_rel: str, coverage: bool = False, nested: Sequence[str] = (),
) -> str:
    """State this run's `output_path` and `advisory_path` in the brief members read; return its path.

    With `coverage`, the section also tells the synthesis to close each `## Requirement coverage`
    row with `evidence: <path#anchor>` or `unresolved gap: <why>`, keeping its revision id.

    The web scope template defaults the synthesis to `<run dir>/synthesis.md`, the run dir being
    the parent of the scratch dir: right for a `docs/research` workdir, `scratch/warp/` (shared by
    every run) for the per-run default. A scratch under `docs/research` is left to that default;
    any other gets `<scratch>/synthesis.md` and `<scratch>/outputs/advisory.md`. An ask or brief
    file under `scratch_rel` gains the section in place; any other brief (a sizing) is never
    edited: `<scratch>/brief.md` points at it and carries the section.

    Each `nested` segment (a mixed run's web half, written under `<scratch>/<name>/`) is given its own
    `<scratch>/<name>/synthesis.md` and `<scratch>/<name>/outputs/advisory.md`, so it never overwrites
    the root segment's report.
    """
    base = scratch_rel.rstrip("/")
    section = ""
    try:
        repo_base = Path(base).relative_to(Path(root).absolute()).as_posix()
    except ValueError:
        repo_base = base
    if repo_base.split("/")[:2] != ["docs", "research"]:
        section = (
            f"{_OUTPUT_PREFIX} Unless this request names another output path, the run writes its final "
            f"document to `{base}/synthesis.md` and its advisory to `{base}/outputs/advisory.md`.\n"
        )
    if section:
        for name in nested:
            section += (
                f"The `{name}` segment writes its own final document to `{base}/{name}/synthesis.md` and its "
                f"advisory to `{base}/{name}/outputs/advisory.md`, never to the root `{base}/synthesis.md`.\n"
            )
    if coverage:
        section += COVERAGE_BINDING + "\n"
    if not section:
        return brief_rel
    own = {f"{base}/{ASK_FILE}", f"{base}/{BRIEF_FILE}"}
    target = root / (brief_rel if brief_rel in own else f"{base}/{BRIEF_FILE}")
    if brief_rel in own:
        existing = target.read_text(encoding="utf-8")
        heading = re.search(r"^## ", existing, flags=re.MULTILINE)
        if heading:
            head, tail = existing[: heading.start()].rstrip("\n"), existing[heading.start():]
            text = (head + "\n\n" if head else "") + section + "\n" + tail
        else:
            text = existing.rstrip("\n") + "\n\n" + section
    else:
        text = f"The brief is `{brief_rel}`; read it first.\n\n{section}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return brief_rel if brief_rel in own else f"{base}/{BRIEF_FILE}"


def _slot_letter(index: int) -> str:
    """0 -> 'A', ..., 25 -> 'Z', for deterministic notebook section letters."""
    return chr(ord("A") + index)


def notebook_slot_map(
    targets: Sequence[Mapping[str, str]],
    given: Sequence[str] = (),
    questions: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Return `(letters, existing_id_bindings)` for the notebooklm segment.

    Worker and brief templates key sections on single uppercase letters (`## Notebook A`, ...).
    Any non-letter `--research-target notebooklm=<id>` (e.g. a NotebookLM UUID) is therefore mapped
    1:1 to a deterministic uppercase letter slot and returned in `existing_id_bindings` as
    `(letter, existing_id)` so workers dispatch on letters while knowing which existing notebook to
    read and query. Single-letter targets (`A`-`Z`) stay unmapped fresh-notebook slots.
    `given` (`--list notebooks=...`) wins as the roster, pairing 1:1 with non-letter targets when
    their counts match. With neither `given` nor targets, defaults to one letter per question or `('A',)`.
    More than 26 notebooks, in `given` or in targets, raises `PipelineEmitRefused`. The shape of a
    `given` value is not judged here; `list_key_refusals` does that.
    """
    nb_refs = [str(t["ref"]) for t in targets if t.get("source") == _NOTEBOOKLM_PIPELINE and t.get("ref")]
    count = max(len(given), len(nb_refs))
    if count > _MAX_NOTEBOOKS:
        raise PipelineEmitRefused(
            [f"{count} notebooks named; a notebooklm run takes at most {_MAX_NOTEBOOKS}, one per letter A-Z"]
        )
    if given:
        roster = tuple(str(g) for g in given)
        non_letter = [r for r in nb_refs if not _NOTEBOOK_LETTER_RE.fullmatch(r)]
        if len(non_letter) == len(roster):
            bindings = tuple(zip(roster, non_letter))
        elif len(nb_refs) == len(roster):
            bindings = tuple((slot, ref) for slot, ref in zip(roster, nb_refs) if not _NOTEBOOK_LETTER_RE.fullmatch(ref))
        else:
            bindings = ()
        return roster, bindings
    if nb_refs:
        reserved = {r for r in nb_refs if _NOTEBOOK_LETTER_RE.fullmatch(r)}
        used = set(reserved)
        roster_list: list[str] = []
        bindings_list: list[tuple[str, str]] = []
        next_idx = 0
        for ref in nb_refs:
            if _NOTEBOOK_LETTER_RE.fullmatch(ref):
                roster_list.append(ref)
            else:
                while _slot_letter(next_idx) in used:
                    next_idx += 1
                letter = _slot_letter(next_idx)
                next_idx += 1
                used.add(letter)
                roster_list.append(letter)
                bindings_list.append((letter, ref))
        return tuple(roster_list), tuple(bindings_list)
    return corpus_default_lists(_NOTEBOOKLM_PIPELINE, questions).get(_NOTEBOOKS_LIST, ()), ()


def notebooks_roster(
    targets: Sequence[Mapping[str, str]], given: Sequence[str], questions: Sequence[str]
) -> tuple[str, ...]:
    """The notebook letter slots the notebooklm segment will fan out over, by emit precedence.

    `given` (a `--list notebooks=` override) wins, then 1:1 letter slots for `targets` whose source
    is notebooklm (UUIDs/IDs mapped to `A`, `B`, ...), then the per-question / single-notebook defaults.
    """
    return notebook_slot_map(targets, given, questions)[0]


def bind_notebooks_roster(
    root: Path,
    scratch_rel: str,
    brief_rel: str,
    roster: Sequence[str],
    existing_ids: Sequence[tuple[str, str]] = (),
) -> str:
    """State the notebooks roster as a hard constraint on the scope stage; return the brief members read.

    The scope stage's `worker_count` and `notebooks` must equal the roster or the run halts, so the
    brief says so. When `existing_ids` binds letters to existing NotebookLM notebook IDs, emit the
    1:1 mapping and instruct scope, scout and workers to read and query those existing notebooks
    rather than recreating them. An empty roster leaves the brief unchanged. An ask or brief file
    under `scratch_rel` gains the section in place; any other brief (a sizing) is never edited:
    `<scratch>/brief.md` points at it and carries the section.
    """
    if not roster:
        return brief_rel
    base = scratch_rel.rstrip("/")
    section = (
        f"{_ROSTER_HEADING}\n\nThis run's notebooks roster has {len(roster)} "
        f"{'entry' if len(roster) == 1 else 'entries'}: {', '.join(f'`{n}`' for n in roster)}. "
        f"The scope stage must return `worker_count` = {len(roster)} and `notebooks` listing exactly "
        "these entries; do not merge, drop or add notebooks. A scope reply that disagrees halts the run. "
        "Letter slots (`A`, `B`, ...) without a bound ID create fresh notebooks from the run's questions and topics "
        "(`notebook_create`, `source_add`, `research_start`); explicit existing notebook IDs are optional reuse targets.\n"
    )
    if existing_ids:
        rows = "".join(f"- Notebook `{letter}` -> existing notebook ID `{nb_id}`\n" for letter, nb_id in existing_ids)
        section += (
            "\n### Existing notebook IDs (reuse — do NOT recreate)\n\n"
            f"{rows}\n"
            "- **Scope:** in each bound `## Notebook <letter>` section, write plain `Source strategy: existing_notebook` "
            "and plain `Notebook ID: <uuid>` copied from the table above; its already-ingested sources are the sources "
            "(no fresh scouting or `research_start` is owed).\n"
            "- **Scout:** do NOT search for fresh sources and do NOT call `notebook_get` (scout has no NotebookLM MCP tools); "
            "record the bound `Notebook ID: <uuid>` under `## Sources for Notebook <letter>` as reused (`existing_notebook`), "
            "and if returning `usable_sources`, emit `{notebook: \"<letter>\", ref: \"existing_notebook:<uuid>\"}`.\n"
            "- **Worker:** do NOT call `notebook_create` for a bound existing notebook; use the bound `Notebook ID` "
            "directly, read its already-ingested sources via `notebook_get` / `source_get_content`, and query it via `notebook_query`.\n"
        )
    own = {f"{base}/{ASK_FILE}", f"{base}/{BRIEF_FILE}"}
    if brief_rel in own:
        target = root / brief_rel
        target.write_text(target.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + section, encoding="utf-8", newline="\n")
        return brief_rel
    rel = f"{base}/{BRIEF_FILE}"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"The brief is `{brief_rel}`; read it first.\n\n{section}", encoding="utf-8", newline="\n")
    return rel


_GATED_STAGES = ("scope", "scout", "workers", "sweep")
_SCRATCH_PREFIX = "{{scratch_dir}}/"

_SCOPE_SCHEMA = {
    "type": "object",
    "properties": {
        "strategy_path": {"type": "string"},
        "worker_count": {"type": "integer"},
        "notebooks": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["strategy_path", "worker_count", "notebooks"],
}

_SCOUT_SCHEMA = {
    "type": "object",
    "properties": {
        "usable_sources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "notebook": {"type": "string"},
                    "ref": {
                        "type": "string",
                        "description": (
                            "A source is usable only when its content was fetched. A 403 or other error "
                            "page, an empty page or a login wall is not usable. A notebook whose strategy "
                            "says research_start contributes one entry with ref research_start. "
                            "A notebook whose strategy says existing_notebook needs no fresh scouting and "
                            "contributes one entry with ref existing_notebook:<notebook_id> (workers read "
                            "its already-ingested sources via notebook_get)."
                        ),
                    },
                },
                "required": ["notebook", "ref"],
            },
        },
    },
    "required": ["usable_sources"],
}


def halt_legs(pipelines: Sequence[str]) -> dict[str, str]:
    """Leg map for the chained script: empty, every segment its own leg. The preflight is present only for a named notebooklm source, so its halt ends the whole run (pipeline_compose), not a leg."""
    return {}


def gate_notebooklm(manifest: Manifest, *, all_existing: bool = False) -> Manifest:
    """The notebooklm manifest with the scope count gate, the scout usable-sources gate and workers fanned over strategy.md's notebooks.

    When `all_existing` is true (every notebook in the roster is bound to an existing NotebookLM ID),
    the scout stage has no fresh notebooks to scout and no NotebookLM MCP tools, so the inline scout
    schema and `halts_unless_nonempty="usable_sources"` gate are omitted; `source-gate` validates the
    bound `Notebook ID` lines in `strategy.md` and workers read and query the existing notebooks directly.
    A stage that already declares a schema or halt keeps it. Refuses a manifest lacking any of the
    stage ids scope, scout, workers and sweep, naming the missing ones.
    """
    ids = {stage.id for stage in manifest.stages}
    missing = [sid for sid in _GATED_STAGES if sid not in ids]
    if missing:
        raise PipelineEmitRefused([
            f"notebooklm manifest lacks stage {sid!r}; the research gate binds scope, scout, workers and sweep"
            for sid in missing
        ])
    schemas = dict(manifest.schemas)
    stages = []
    for stage in manifest.stages:
        if stage.id == "scope":
            if stage.schema is None:
                schemas["<inline:scope>"] = _SCOPE_SCHEMA
                stage = replace(stage, schema="<inline:scope>")
            if stage.halts_unless_count is None:
                stage = replace(stage, halts_unless_count=HaltCount(("worker_count", "notebooks"), "notebooks"))
        elif stage.id == "scout":
            if not all_existing:
                if stage.schema is None:
                    schemas["<inline:scout>"] = _SCOUT_SCHEMA
                    stage = replace(stage, schema="<inline:scout>")
                if stage.halts_unless_nonempty is None:
                    stage = replace(stage, halts_unless_nonempty="usable_sources")
        elif stage.id == "workers":
            stage = replace(stage, fan_out=FanOut(kind=FAN_OUT_OVER, source="scope", field="notebooks"))
        stages.append(stage)
    return replace(manifest, stages=tuple(stages), schemas=schemas)


def claims_output(manifest: Manifest) -> str:
    """The sweep stage's output path relative to the segment's scratch dir."""
    sweep = next(stage for stage in manifest.stages if stage.id == "sweep")
    return sweep.output.removeprefix(_SCRATCH_PREFIX)


def compare_output(manifest: Manifest) -> str:
    """The repo-compare manifest's single stage output relative to its segment dir."""
    return manifest.stages[-1].output.removeprefix(_SCRATCH_PREFIX)


def synthesis_output(manifest: Manifest) -> Optional[str]:
    """The first stage output whose basename is `synthesis.md`, relative to its segment dir, else None."""
    for stage in manifest.stages:
        if PurePosixPath(stage.output).name == "synthesis.md":
            return stage.output.removeprefix(_SCRATCH_PREFIX)
    return None


def _ref_slug(ref: str) -> str:
    parts = [p for p in re.split(r"[/\\]", ref.rstrip("/\\")) if p]
    return _slug(parts[-1]) if parts else ""


def _write_brief(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def bind_seed_briefs(
    root: Path, scratch_rel: str, members_brief: str, seeds: Sequence[Mapping[str, str]],
) -> dict[str, str]:
    """`{pipeline: brief_rel}` for each non-repo pipeline a seed feeds; repo seeds are `bind_repo_targets`'.

    Writes `<scratch>/seeds-<pipeline>/brief.md`: it points at the members brief and its `## Seeds`
    section lists that pipeline's seed URLs and no others. Raises ValueError on an unknown seed kind.
    """
    by_source: dict[str, list[tuple[str, str]]] = {}
    for seed in seeds:
        kind = seed.get("kind")
        source = rc.SEED_KIND_SOURCE.get(kind)
        if source is None:
            raise ValueError(f"research.seeds kind {kind!r} is not one of {list(rc.SEED_KINDS)}")
        if source != REPO_PIPELINE:
            by_source.setdefault(source, []).append((kind, seed["url"]))
    out: dict[str, str] = {}
    base = scratch_rel.rstrip("/")
    for source, rows in by_source.items():
        rel = f"{base}/seeds-{source}/{BRIEF_FILE}"
        _write_brief(root, rel, (
            f"The brief is `{members_brief}`; read it first.\n\n"
            "## Seeds\n\nThe PM named these sources to study. Start from them.\n\n"
            + "".join(f"- {kind}: {url}\n" for kind, url in rows)
        ))
        out[source] = rel
    return out


def bind_repo_targets(
    root: Path, scratch_rel: str, members_brief: str, targets: Sequence[Mapping[str, str]],
    seeds: Sequence[Mapping[str, str]] = (), primary: bool = False,
) -> tuple[list[tuple[str, str]], str]:
    """Per-ref repo segment (key, brief_rel) pairs and the compare brief path.

    Refs are the repo targets, then the repo seeds. Without seeds, under two repo targets gives
    ([], ""). With a repo seed every ref gets a segment; the compare brief is "" under two refs.
    With `primary`, a lone ref also gets a keyed segment.

    Key i (1-based, ref order) is `repo-<i>-<slug of the ref's last path component>`, cut to
    MAX_SLUG_LEN. Writes `<scratch>/<key>/brief.md` per ref and `<scratch>/repo-compare/brief.md`.
    A seed's brief names the URL and the clone dir `<scratch>/<key>/clone`; the segment's scope
    stage runs the clone, this function spawns nothing.
    Refuses a ref with no slug-able character (PipelineEmitRefused naming the ref index).
    """
    refs = [t.get("ref", "") for t in targets if t.get("source") == REPO_PIPELINE]
    seed_urls = [s["url"] for s in seeds if rc.SEED_KIND_SOURCE.get(s.get("kind")) == REPO_PIPELINE]
    if len(refs) < (1 if primary else 2) and not seed_urls:
        return [], ""
    seed_from = len(refs)
    refs = refs + seed_urls
    base = scratch_rel.rstrip("/")
    keys: list[tuple[str, str]] = []
    reasons: list[str] = []
    for index, ref in enumerate(refs, start=1):
        slug = _ref_slug(ref)
        if not slug:
            reasons.append(f"repo {'seed' if index > seed_from else 'target'} {index} ({ref!r}) has no letter or digit to slug")
            continue
        prefix = f"{REPO_PIPELINE}-{index}-"
        key = (prefix + slug)[:MAX_SLUG_LEN].rstrip("-")
        keys.append((key, ref))
    if reasons:
        raise PipelineEmitRefused(reasons)
    segments: list[tuple[str, str]] = []
    for index, (key, ref) in enumerate(keys):
        rel = f"{base}/{key}/{BRIEF_FILE}"
        if index < seed_from:
            body = (
                f"This segment studies the repo research target `{ref}` alone. It is the primary repo, "
                "and no other repo target is folded in.\n\n"
            )
        else:
            clone = f"{base}/{key}/clone"
            body = (
                f"This segment studies the repo seed `{ref}` alone. It is a remote repo: when `{clone}` "
                f"is absent, shallow-clone it there (`git clone --depth 1 -- {ref} {clone}`), then treat "
                "the clone as the primary repo. No other repo is folded in.\n\n"
            )
        _write_brief(root, rel, (
            f"The brief is `{members_brief}`; read it first.\n\n" + body
            + "A requested output path in the brief does not apply here; write only under this segment's scratch dir.\n"
        ))
        segments.append((key, rel))
    if len(keys) < 2:
        return segments, ""
    rows = "".join(
        f"- `{key}`: `{ref}`\n  - `{base}/{key}/synthesis.md`\n"
        f"  - `{base}/{key}/synthesis-pass-2.md` (read when present, for a deepest run)\n"
        for key, ref in keys
    )
    compare_rel = f"{base}/{REPO_COMPARE_PIPELINE}/{BRIEF_FILE}"
    _write_brief(root, compare_rel, (
        f"The brief is `{members_brief}`; read it first.\n\n"
        f"## Repo segments\n\n{rows}\n"
        "Compare the repos against the ask, rank them with the reason for each rank, "
        "and cite each claim to the segment synthesis it came from. "
        "A segment with no synthesis halted: name it as unranked rather than omit it.\n"
    ))
    return segments, compare_rel


def bind_gap_briefs(
    root: Path, scratch_rel: str, base_brief: str, pipelines: Sequence[str], repo_synthesis_rels: Sequence[str],
) -> dict[str, str]:
    """`{pipeline: brief_rel}` for each non-repo, non-preflight pipeline that runs after the repo segments.

    Writes `<scratch>/<pipeline>-after-repo/brief.md`: it embeds `base_brief`, lists each repo synthesis
    path, tells the segment to scope its survey to those syntheses' `## Open Questions`, and ranks
    code claims above web claims. Repo, repo-compare and preflight pipelines get none.
    """
    skip = {REPO_PIPELINE, REPO_COMPARE_PIPELINE, rc.PREFLIGHT_PIPELINE}
    base = scratch_rel.rstrip("/")
    rows = "".join(f"- `{rel}`\n" for rel in repo_synthesis_rels)
    out: dict[str, str] = {}
    for pipeline in pipelines:
        if pipeline in skip or pipeline in out:
            continue
        rel = f"{base}/{pipeline}-after-repo/{BRIEF_FILE}"
        _write_brief(root, rel, (
            f"The brief is `{base_brief}`; read it first.\n\n"
            f"## Repo syntheses\n\n{rows}\n"
            "Read each synthesis's `## Open Questions` section first and scope your survey to those "
            "open questions, not to the whole ask again.\n\n"
            "Rank code claims above web claims: where a web or NotebookLM claim contradicts a repo "
            "synthesis, the repo claim stands and the conflict is named.\n"
        ))
        out[pipeline] = rel
    return out


def _deep_roster(sources: Sequence[str], ue_route: Optional[Mapping[str, str]] = None) -> list[dict[str, str]]:
    roster = [{"slug": role, "agent_type": rc.UNBLOCK_ROLE_AGENT_TYPE} for role in rc.UNBLOCK_ROLES]
    if ue_route:
        sources = [rc.UE_SOURCE, *(s for s in sources if s != rc.UE_SOURCE)]
    for source in sources or ("web",):
        agent_type = ue_route["agent_type"] if ue_route and source == rc.UE_SOURCE else rc.SOURCE_SPECIALIST.get(source)
        if agent_type and not any(m["slug"] == source for m in roster):
            roster.append({"slug": source, "agent_type": agent_type})
    return roster


def roster_gaps(roster: Sequence[Mapping[str, str]], pipelines: Sequence[str]) -> list[str]:
    """Source slugs the run's own pipelines name that have a specialist yet no roster member.

    A source whose corpus pipeline runs ahead of the unblock team feeds the challenge stage, which
    may then address it by slug; a roster without that member crashes the run mid-flight.
    """
    on_roster = {m["slug"] for m in roster}
    return [p for p in pipelines if p in rc.SOURCE_SPECIALIST and p not in on_roster]


def _has_local_target(question: str | Mapping) -> bool:
    """Whether a raw or normalised question names a local target (any input form)."""
    if not isinstance(question, Mapping):
        return False
    entries = question["targets"] if "targets" in question else [question]
    return any(_split_entry(e)[0] == "local" for e in entries if isinstance(e, (str, Mapping)))


def segments_for(
    shape: rc.ShapeResult,
    *,
    brief_rel: str,
    scratch_rel: str,
    questions: Sequence[str | Mapping] = (),
    sources: Sequence[str] = (),
    targets: Sequence[Mapping[str, str]] = (),
    mode: str = rc.DEFAULT_SCOUT_MODE,
    repo_segments: Sequence[tuple[str, str]] = (),
    compare_brief: str = "",
    seed_briefs: Mapping[str, str] | None = None,
    gap_briefs: Mapping[str, str] | None = None,
    ue_route: Mapping[str, str] | None = None,
) -> list[tuple[str, PipelineInputs]]:
    """One `(pipeline, PipelineInputs)` per manifest in `shape["pipelines"]`, in order.

    Every segment binds `brief_rel` and `scratch_rel` and the flags `shape["flags"]` names for its
    pipeline. The scouts segment carries the slugs of `questions` (with none, or in combine `mode`,
    the one entry `question`, the bare or combined ask), the list `probes` (slugs of the questions
    with a local target; combine: `question` when any has one) and the flag `local_probe`
    (true iff `probes` is non-empty); the unblock segment carries the unblock roster, three role members plus
    one specialist per `sources` entry that has one; the notebooklm segment carries the refs of
    the `targets` whose source is notebooklm as its notebooks. `CORPUS_DEFAULT_LISTS` is bound by
    the caller, which sees which lists each loaded manifest declares. With `repo_segments`, the
    `repo` pipeline expands to one keyed segment per `(key, brief_rel)` entry, followed by one
    `repo-compare` segment bound to `compare_brief`, omitted when that is "". A pipeline named in
    `seed_briefs` binds that brief in place of `brief_rel`; one in `gap_briefs` binds that brief
    over both. With `ue_route` (a UE repo's route) every shape pipeline keeps its segment, `web` included, and the unblock
    roster leads with the route's agent ahead of the named sources.
    """
    seed_briefs = {**(seed_briefs or {}), **(gap_briefs or {})}
    shaped_flags = shape.get("flags") or {}
    segments: list[tuple[str, PipelineInputs]] = []
    pipelines = list(shape["pipelines"])
    for pipeline in pipelines:
        flags: dict[str, str | bool] = dict(shaped_flags.get(pipeline) or {})
        lists: dict[str, tuple] = {}
        if pipeline == rc.SCOUTS_PIPELINE:
            if mode not in rc.SCOUT_MODES:
                raise PipelineEmitRefused([f"scout mode {mode!r} is not one of {', '.join(rc.SCOUT_MODES)}"])
            slugs = scout_slugs(questions) if questions else []
            local = [slug for slug, q in zip(slugs, questions) if _has_local_target(q)]
            if mode == "combine" or not slugs:
                slugs = [rc.COMBINED_SCOUT_ITEM]
            lists[_QUESTIONS_LIST] = tuple(slugs)
            # Bound only when a question has a local target: a manifest that predates the probe
            # stage (DoE's live one, until it ships) refuses any undeclared list or flag.
            if local:
                lists[rc.PROBES_LIST] = (rc.COMBINED_SCOUT_ITEM,) if mode == "combine" else tuple(local)
                flags[rc.LOCAL_PROBE_FLAG] = True
        elif pipeline == rc.DEEP_PIPELINE:
            roster = _deep_roster(sources, ue_route)
            gaps = roster_gaps(roster, pipelines)
            if gaps:
                raise PipelineEmitRefused([
                    f"unblock roster ({', '.join(m['slug'] for m in roster)}) lacks source slug(s) the run "
                    f"addresses: {', '.join(gaps)}; add them to research.sources "
                    f"(sizing-assemble --research-source {','.join([*sources, *gaps])})"
                ])
            lists[_ROSTER_LIST] = tuple(roster)
        elif pipeline == _NOTEBOOKLM_PIPELINE:
            if any(t.get("source") == _NOTEBOOKLM_PIPELINE and t.get("ref") for t in targets):
                roster, _ = notebook_slot_map(targets)
                if roster:
                    lists[_NOTEBOOKS_LIST] = roster
        if pipeline == REPO_PIPELINE and repo_segments:
            for key, key_brief in repo_segments:
                segments.append((pipeline, PipelineInputs(
                    brief=key_brief, subjects=(), scratch_dir=scratch_rel, flags=dict(flags), lists=dict(lists), segment_key=key,
                )))
            if compare_brief:
                segments.append((REPO_COMPARE_PIPELINE, PipelineInputs(
                    brief=compare_brief, subjects=(), scratch_dir=scratch_rel,
                    flags=dict(shaped_flags.get(REPO_COMPARE_PIPELINE) or {}), lists={},
                )))
            continue
        segments.append(
            (pipeline, PipelineInputs(brief=seed_briefs.get(pipeline, brief_rel), subjects=(), scratch_dir=scratch_rel, flags=flags, lists=lists))
        )
    return segments
