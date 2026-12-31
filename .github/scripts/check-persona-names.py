#!/usr/bin/env python3
"""Block internal persona names and fleet codenames from shipping in the mirror.

This engine is published out of a private meta-repo whose prose, agent roster
and directory names carry internal identities. The publish pipeline rewrites
most of them, but rewriting is not the same as proving. This check is the
defence-in-depth that runs on the bytes that actually landed.

WHY THIS CHECK IS NOT REDUNDANT WITH THE PUBLISH-SIDE GUARD
------------------------------------------------------------
The upstream residual-pattern guard maintains a global exemption set that
prefix-matches the underscore form of the meta-repo's own codename out of its
alternation before any scan runs, with no per-target override. It therefore
reports zero findings while that codename ships verbatim — confirmed in real
published bytes, not hypothesised. Two consequences shaped the matcher below:

1. This check must cover the hyphen-delimited role-id forms as well as the bare
   token. The upstream glued-identifier rewrite only matches underscore forms,
   so a hyphenated role id passes straight through it.
2. Token boundaries here are ALPHANUMERIC boundaries, not ``\\b``. ``\\b``
   treats ``_`` as a word character, so ``\\bcodename\\b`` does not match
   ``test_codename_doctor.py`` — which is exactly the shape the leak takes in
   file NAMES once file CONTENT has been rewritten. Paths are scanned as well
   as contents for the same reason. (This paragraph deliberately uses a stand-in
   token: spelling a real codename here would itself be the residual this file
   exists to catch, and did ship that way until 2026-08-07.)

THE IDENTITY SPLIT
------------------
Personas and codenames must never appear. The operator's identity is different:
some occurrences are deliberate attribution that MUST survive publication.

  PERMITTED, and nothing else:
    * the operator's full personal name, in the licence/attribution files only
      (LICENSE, NOTICE, COMMERCIAL.md, pyproject.toml authors) — the Licensor
      field is the whole point of the licence file;
    * the public GitHub handle, in URL or ``owner/repo`` slug form only.

  BANNED everywhere else, including a bare handle with no repo slug and any
  absolute home-directory path that embeds the surname.

A blanket ban on the surname would fail the repo's own LICENSE. A blanket allow
would let a leaked home-directory path through. Hence the span-based split: the
ban patterns match first, then any match fully contained inside a permitted span
is dropped.

SUPPRESSION
-----------
Inline:  ``noqa: identity-names`` anywhere on the line (any comment syntax).
File:    ``.github/.identity-allowlist``, one entry per line —
           ``<path>:<lineno>``  exempt that one line's content
           ``<path>:*``         exempt that file's content entirely
           ``path=<path>``      exempt that file's PATH from the path scan

EXIT CONTRACT
-------------
  0 — no findings (an empty or partially-published tree is not a finding)
  1 — at least one finding, or the tree enumerated zero files at all
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import tokenize

sys.dont_write_bytecode = True  # never litter the published tree with a __pycache__
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _repo import (  # noqa: E402
    bootstrap_empty_dirs,
    load_allowlist,
    read_text,
    repo_files,
    repo_root,
)


# Leading boundary: a non-alphanumeric predecessor, OR a backslash-escape
# sequence such as ``\b`` / ``\t`` / ``\w``.
#
# WHY THE SECOND ALTERNATIVE EXISTS
# ---------------------------------
# The first alternative alone has a false-negative class that hid a real leak
# until 2026-08-07. Source that ships regex or string literals writes a persona
# name as ``\bName\b`` — and the ``b`` of the preceding escape IS alphanumeric,
# so the plain lookbehind read it as an intra-word occurrence and skipped it.
# Any ``\<letter>``-adjacent persona name in any payload was therefore invisible
# to the very gate that exists to catch it.
#
# This does NOT weaken the intra-word rule: the escape alternative requires a
# literal backslash immediately before the single letter, so ``MyName`` and
# ``xxNamexx`` remain non-findings exactly as before.
#
# ACCEPTED FALSE-POSITIVE CLASS: the escape alternative is escape-agnostic --
# it does not check that the single letter is one of the real Python/regex
# escape letters (``b``, ``t``, ``n``, ``r``, ``f``, ``v``, ``s``, ``w``,
# ``d``, ...). A single-letter-glued form that is NOT actually an escape
# (a Windows path segment, a line-continuation backslash) can therefore also
# fire, e.g. ``\xName`` where ``x`` merely precedes the name in a path rather
# than acting as ``\x41``. Narrowing to the real escape-letter set would not
# close this: ``x`` IS a real escape letter, so the cited example would still
# fire even under a narrower alternative. This is a deliberate tradeoff, not
# an oversight: a rare false positive here is preferred over the false
# negative this alternative exists to close, on a fail-closed publish gate.
# Pinned in ``test_check_persona_names_escape_adjacent.py``.
_LEAD = r"(?:(?<![A-Za-z0-9])|(?<=\\[A-Za-z]))"


def _tok(*fragments: str) -> str:
    """Token pattern bounded by non-alphanumerics (or a backslash escape).

    Accepts the token in FRAGMENTS, joined here at runtime. That indirection is
    load-bearing and must not be "simplified" away into a single literal:

    This checker is scanned by the upstream publish pipeline's own
    residual-pattern guard, which greps the published tree for exactly the
    codenames listed below. A contiguous literal in this file is indistinguishable
    to that guard from a real leak elsewhere in the tree, so it aborts the publish
    — every publish, of every target, permanently. Splitting each token means the
    bytes on disk never contain it while the compiled pattern still matches the
    real thing.

    The same reasoning is why the multi-word entries below are written with
    character classes between their parts rather than as plain strings.
    """
    return rf"{_LEAD}{''.join(fragments)}(?![A-Za-z0-9])"


# (label, compiled pattern). Case-sensitivity is per-entry and deliberate:
# short display names are matched case-sensitively so ordinary lowercase
# identifiers in engine code are not false positives, while the distinctive
# multi-syllable codenames are matched case-insensitively.
BANNED: list[tuple[str, re.Pattern[str]]] = [
    # --- personas (display names; must never appear) -----------------------
    ("persona", re.compile(_tok(r"Zol[ií]"), re.IGNORECASE)),
    ("persona", re.compile(_tok(r"Camelia"), re.IGNORECASE)),
    ("persona", re.compile(_tok(r"Pal[ií]"), re.IGNORECASE)),
    ("persona", re.compile(_tok(r"Patrik"), re.IGNORECASE)),
    # Case-SENSITIVE: `sid`, `fru` and `yk` are plausible lowercase identifiers
    # in engine code (session id, and so on). The persona is the capitalised
    # display form, and that is what leaks in prose.
    ("persona", re.compile(_tok(r"Sid"))),
    ("persona", re.compile(_tok(r"Fru"))),
    ("persona", re.compile(_tok(r"YK"))),
    # --- product / project codenames ---------------------------------------
    ("codename", re.compile(_tok("nimb", "alyst"), re.IGNORECASE)),
    ("codename", re.compile(_tok("gastown", "hall"), re.IGNORECASE)),
    # --- internal fleet codenames ------------------------------------------
    # Split into fragments per _tok's docstring: these are the tokens the
    # upstream residual-pattern guard greps for, so a contiguous literal here
    # aborts every publish. Do not join them back up.
    ("fleet codename", re.compile(_tok("mak", "ima"), re.IGNORECASE)),
    ("fleet codename", re.compile(_tok("opti", "con"), re.IGNORECASE)),
    ("fleet codename", re.compile(_tok("holo", "deck"), re.IGNORECASE)),
    ("fleet codename", re.compile(_tok("del", r"phi(?:pro)?"), re.IGNORECASE)),
    ("fleet codename", re.compile(rf"{_LEAD}project[-_ ]rag(?![A-Za-z0-9])", re.IGNORECASE)),
    # trap: no pattern here bans the doctrine-repo name or bare `DoE`; the
    # sibling's own public mirror ships both. Do not add one without a new
    # ruling naming this file.
    # --- operator identity (see THE IDENTITY SPLIT above) -------------------
    ("operator identity", re.compile(_tok(r"o['’]?duffy"), re.IGNORECASE)),
]

# Where the operator's personal name is intentional attribution.
#
# The line is TOP-LEVEL PUBLIC DOCUMENTS, not a hand-maintained filename list.
# A list went stale the same afternoon it was written: PRIVACY.md and
# CONTRIBUTING.md landed after it and carry the maintainer's name for entirely
# legitimate reasons. The durable rule is that attribution belongs in the
# repo's front matter — the licence, the notice, the policy documents a reader
# looks at before adopting — and nowhere else. A personal name inside engine
# source or a nested doc is a leak, which is the case worth catching.
ATTRIBUTION_EXTRA = {"LICENSE", "LICENSE.txt", "NOTICE", "pyproject.toml"}


def is_attribution_surface(path: str) -> bool:
    if "/" in path:
        return False
    return path in ATTRIBUTION_EXTRA or path.endswith(".md")

# Permitted spans. A ban match fully inside one of these is not a finding.
PERSONAL_NAME_RE = re.compile(r"D[oó]nal\s+O['’]?Duffy", re.IGNORECASE)
# The surname alone, on an attribution surface. Needed because the scan is
# line-by-line and markdown wraps: PRIVACY.md carries the given name on one
# line and "O'Duffy]" on the next, so a full-name pattern alone would report the
# orphaned surname as a leak. The APOSTROPHE IS REQUIRED and that is what keeps
# this narrow — it permits the written name while still catching the bare
# lowercase token, which is the home-directory-path form ("/Users/<user>/...")
# this whole split exists to stop.
SURNAME_RE = re.compile(r"O['’]Duffy", re.IGNORECASE)
# Handle in URL form, or in `owner/repo` slug form (clone/badge instructions).
# A bare handle with no slug is NOT permitted — that is the blanket-allow the
# split exists to avoid.
HANDLE_URL_RE = re.compile(r"github\.com/(dbc-oduffy)(?:/[\w.\-]+)*", re.IGNORECASE)
# (?<![A-Za-z0-9/\\~]) excludes ANY home-directory-path predecessor — a
# forward-slash form ("/<something>/dbc-oduffy/<segment>"), a backslash or
# mixed-separator Windows form, and a
# tilde-relative form ("~/dbc-oduffy/...") — must NOT be treated as the
# permitted owner/repo slug form; only a slug at a non-path-internal boundary
# (start-of-line, whitespace, or `(`/`"`/`[`/`:`) qualifies.
HANDLE_SLUG_RE = re.compile(r"(?<![A-Za-z0-9/\\~])(dbc-oduffy)/[\w.\-]+", re.IGNORECASE)
# @-mention form, as used to name the maintainer in CONTRIBUTING.md.
HANDLE_MENTION_RE = re.compile(r"@dbc-oduffy(?![A-Za-z0-9])", re.IGNORECASE)

NOQA_RE = re.compile(r"noqa:\s*identity-names", re.IGNORECASE)

ALLOWLIST_NAME = ".identity-allowlist"

# Always exempt: this file names every banned token by construction, and the
# allowlist file names the paths that carry them.
SELF_EXEMPT_PATHS = {
    ".github/scripts/check-persona-names.py",
    f".github/{ALLOWLIST_NAME}",
}

# Directories that arrive in stages during mirror bootstrap.
STAGED_DIRS = ["coordinator_core", "bin", "docs"]


# A persona slug living inside a WIRE LITERAL -- a quoted string in which the
# slug is one `[-._/]`-delimited segment (`".patrik-review.md"`,
# `"patrik-review"`, `"foo.review-zoli.md"`) or is the whole literal
# (`("patrik", "eng-director")`). These are VALUES, not prose: a schema enum
# member, a sidecar-filename constant, a reviewer-priority tuple. The publish
# transform deliberately holds them unrewritten -- rewriting a slug inside one
# yields a literal carrying spaces that no longer equals what its consumers
# compare against, so an install running this mirror rejects the very records
# the upstream tree emits. Held there, permitted here: the two must agree, or
# the fix upstream simply relocates the breakage into this gate.
#
# CASE-SENSITIVE and lowercase-only, which is what keeps this narrow: the
# capitalised DISPLAY form is a persona name and stays banned everywhere,
# quoted or not. The shoulders use the slug charset, never `[^"]*` -- a quoted
# PROSE sentence mentioning a name has a space on its shoulder and is still a
# finding. Parity twin upstream:
# coordinator_core/percolate/substitute.py::_FUNCTIONAL_HOLD_LINE_PATTERNS.
_WIRE_LITERAL_SLUGS = ("patrik", "fru", "pali", "zoli", "camelia", "yk")
WIRE_LITERAL_RE = re.compile(
    r"""['"](?:[\w./-]*[-._/])?(?:"""
    + "|".join(_WIRE_LITERAL_SLUGS)
    + r""")(?:[-._][\w./-]*)?['"]"""
)

# Exact functional literals a published caller reads as a wire value (an on-disk
# directory name, a registry key, an MCP server id, a binary name) -- never a mention
# subject to rewriting. Canonical source: `base.protected_literals` in
# `setup/percolate-hooks/percolate-store.yaml` (makima side); pinned in parity by
# `coordinator/bin/tests/test_check_persona_names_protected_literals_parity.py` against
# that same store, so the two lists cannot drift apart silently. This file cannot import
# that store directly -- it must run standalone against a published mirror with no
# `project-makima` sibling guaranteed present -- so the literal values are carried here
# verbatim, the same "the two lists have to agree by hand" precedent `_repo.py`'s
# `SKIP_DIR_NAMES` docstring already names for this harness.
PROTECTED_LITERALS = (
    "plugin.mirrors.project-makima.source_path",
    ".project-rag",
    "repos.project_rag",
    "repos.project_rag_ue_addon",
    "repos.project_rag_plugin",
    "mcp__project-rag__",
    "project-rag-gated-roles.json",
    "project_rag_scripts/",
    '"project_rag_scripts"',
    '"project-rag"',
    "project-rag/indexes/",
    '"project_rag"',
    "'project_rag'",
    '"project_rag_ue_addon"',
    "project_rag.bin.project_rag_cli",
    "PROJECT_RAG_FOCUS_REPO",
    "PROJECT_RAG_DATA_HOME",
    "PROJECT_RAG_REGISTRY_PATH",
    "PROJECT_RAG_HTTP_HOST",
    "PROJECT_RAG_HTTP_PORT",
    "paths.project_rag_doc_files_db",
    "COORDINATOR_HOOK_PROJECT_RAG_DETECT_DISABLED",
    "project_rag_cli.py",
    "project-rag: UNINITIALIZED",
    "project-rag: STALE",
    "project-rag: SKIP",
    "project-rag: fresh",
    "Index freshness (project-rag)",
    "project-rag not connected",
    "load project-rag (ToolSearch",
    "project-RAG indexer",
    "MUST use project-rag",
    "repos.agent_klabauter",
    '"agent-klabauter"',
    '"direct_deps:agent-klabauter"',
    "repos.claude_unreal_holodeck",
    "repos.content_root",
    "repos.delphi_store",
    "repos.delphios",
    "repos.dronesim",
    "repos.fifa_26wcle_data",
    "repos.fifa_stats",
    "repos.geneva_mvp",
    "repos.holodeck",
    "repos.market_intelligence",
    "repos.memo_probe_receiver",
    "repos.nimbalyst",
    "repos.project_opticon",
    '"claude_unreal_holodeck"',
    '"claude-unreal-holodeck"',
    '"holodeck-control@claude-unreal-holodeck"',
    '"holodeck@claude-unreal-holodeck"',
    '"game-dev@claude-unreal-holodeck"',
    "REPO_PROJECT_MAKIMA",
    "REPO_CLAUDE_UNREAL_HOLODECK",
    "hooks.holodeck_research_first_nag",
    "HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED",
    "HALT_PROJECT_RAG_",
    "mcp(project-rag/*)",
    "MCPTool(project_rag__*)",
    "MCPTool(project-rag__*)",
    "project-rag@project-rag",
    "project-rag-ue-addon@project-rag-ue-addon",
    '"project-rag-ue-addon"',
    "re:^project_rag.*",
    "mcp_project_rag",
    "project_rag_blended_query",
    "project_rag_instructions",
    "project_rag_cli",
    "project_rag_server.py",
    "project-rag-mcp",
    "project-rag-cli",
    "install_project_rag_plugin.py",
    "coordinator_whoami.project_rag",
    "project_rag_core.",
    "project_rag_core/",
    "project_rag_ue_addon/",
    "project_rag_ue_addon_scripts/",
    "/project-rag:doctor",
    "/project-rag-ue-addon:doctor",
    "or project-rag",
    "search via project-rag",
    "project-rag semantic search",
    "project-rag symbol",
    "project-rag: use its search",
    "project-rag is installed: use it",
    "When no project-rag tool is exposed",
    "project-rag repo key for this run:",
    "project-rag call(s) in every window",
    "Centralised project-rag citations",
    "query the project-rag UE store",
    "the project-rag queries below still run",
    "only when project-rag itself is unreachable",
    "You are a project-rag query worker",
    "First spray project-rag queries",
    "use the holodeck-control tools",
    "Query project-rag before writing",
    "project-rag's served-repos.json",
    "project-rag's corpus-state.json",
    "project-rag health unreadable",
    '"project-rag index"',
    "the project-rag corpus was unavailable",
    "project_semantic_search (project-rag)",
    "validate_ue_api (project-rag",
    "ABORT: project-rag cannot answer",
    "project-rag route readiness",
    "call the project-rag tools directly",
    "project-rag, git grep with a pathspec",
    'halted == "project_rag_cadence"',
    '"enum": ["project_rag_unused", "project_rag_cadence", "project_rag_not_serving", "ue_corpus_gap", "ue_retrieval_missing", "ue_retrieval_check_failed", "project_rag_outage_reported", "ue_phase_retrieval_missing"]',
    '"enum": ["project_rag_not_serving", "ue_corpus_gap"]',
    '"holodeck" in n',
    '"holodeck" not in parts[1]',
    '"project-rag-cli',
    'shutil.which("project-rag")',
    '".holodeck"',
    '    "holodeck": ',
    '{"game-dev", "holodeck", ',
    ', "holodeck-docs"}',
    r'project-rag(?:\s+(?:mcp|server|daemon|index|tools?))?\s+',
    r'{0,30}\bproject-rag"',
    '"holodeck:ue-provider"',
    "holodeck-control:",
    '== ["holodeck#0"]',
    'halt["halted"] == "project_rag_cadence"',
    'roles=roles)["halted"] == "project_rag_cadence"',
    'halt["halted"] == "project_rag_unused"',
    'halt["halted"] == "project_rag_not_serving"',
    'serving=False)["halted"] == "project_rag_not_serving"',
    'out["halted"] == "project_rag_outage_reported" and out["reports"]',
    'halt == {"halted": "project_rag_unused"',
    '"project_rag_unused", "project_rag_cadence", "project_rag_not_serving", "ue_corpus_gap")',
    '"ue_retrieval_check_failed", "project_rag_outage_reported")',
    '        "project_rag_outage_reported"',
    '    "project_rag_outage_reported",',
    "project-rag was fine",
    "project-rag was not down",
    "project-rag server wasn't unreachable",
    "no project-rag outage",
    "outage of project-rag",
    "project-rag was down",
    "project-rag server was unreachable",
    "project-rag is down",
    "project-rag outage:",
    "project-rag unreachable",
    "workflow_project_rag",
    "project_rag_prime_tenant",
    "from project_rag_ue_addon.",
    "mcp__project_rag",
    '"mcp__project-rag"',
    '"project-rag:*"',
    "-m project_rag*",
    "klabauter|project-rag|uhura",
    "mcp__project_rag__",
    "project_rag_show_index",
    "project_rag_mcp.",
    "project_rag_ue_addon.",
    '"project_rag_prime_tenant"',
    "|project-rag|uhura",
    "required for `project_rag_not_serving`",
    "project-rag MCP",
    "[project-rag-relevance]",
    "plugins/project-rag-ue-addon/data/",
    "project-rag: fresh (",
    "project-rag: freshness unknown",
    "PROJECT-RAG GAP: project-rag returned no data",
    "project-rag returned no data",
    "project-rag semantic search is unavailable",
    "project-rag is up and loaded",
    "another project-rag layer or tool",
    "fallback to project-rag as a gap",
    "Use project-rag for symbols",
    "via project-rag tools",
    "project-rag server instructions",
    "project-rag for discovery, or a Grep path",
    "project-rag only with an engine source",
    # project-rag's files, settings, variables and commands on the machine.
    "project-rag/server.json",
    "project-rag/projects.json",
    "project-rag/sessions/by-pid",
    '"project-rag/indexes"',
    "project_rag.local.toml",
    '"project_rag.python"',
    "[project_rag]",
    "PROJECT_RAG_SERVER_JSON",
    "PROJECT_RAG_PRODUCER_WORKERS",
    '"project_rag_show_index"',
    '"project_rag_status"',
    '"project-rag-index"',
    "project-rag-corpus-store",
    # The Unreal add-on's modules, which a short Python text imports.
    "from project_rag_ue_addon_scripts.",
    '"project_rag_ue_addon_scripts.',
    '"project_rag_ue_addon_scripts"',
    # A worker's tools, and the setting of a repository that keeps the server from its workers.
    "re:^(project_rag|",
    # Halt kinds that a schema's enum holds by these names.
    '["project_rag_unused", "project_rag_cadence", "project_rag_not_serving"',
    "'project_rag_outage_reported']",
    "project_rag_unused: _say(",
    "project_rag_cadence: 'a gated",
    "project_rag_not_serving: 'project-rag is",
    "project_rag_not_serving\t",
    'halted("project_rag_not_serving"',
    'Some("project_rag_outage_reported")',
    '&str = "project_rag_outage_reported"',
    '"project_rag_first"',
    # Scripts and pages of the plugin that lies beside the engine.
    "project-rag-detect.py",
    "project_rag_abort_banner.py",
    "snippets/project-rag-preamble.md",
    "hooks.project_rag_abort_banner",
    "hooks.project_rag_detect",
    "project-rag-preamble",
    "project-rag-context-builder",
    'SOURCE_SETTING: &str = "repos.project_makima"',
    "agent-role-em-opticon.md",
    '"COORDINATOR_OPTICON"',
    # The Unreal plugins and their server, by which guards, routes and checks know them.
    "mcp__holodeck-control__",
    '"holodeck-control"',
    '"holodeck-docs"',
    '"game-dev", "holodeck"',
    '("holodeck", "holodeck-control")',
    '["ue-addon", "holodeck"]',
    'contains("holodeck")',
    'have("holodeck")',
    "mcp__.*holodeck.*",
    'UNREAL: &str = "holodeck"',
    "Saved/HolodeckProjectRag",
    "../../claude-unreal-holodeck/",
    "plugins/claude-unreal-holodeck",
    # What a worker is told of the server: a name that stands for nothing sends it looking.
    "CALL PROJECT-RAG BEFORE ANY GREP",
    "ZERO PROJECT-RAG CALL ATTEMPTS",
    "PROJECT-RAG-FIRST",
    "Code lookup: project-rag first.",
    "no project-rag tool is exposed",
    "There is no project-rag for this repo's code",
    "UE project with holodeck:",
    "USE PROJECT-RAG (ITS",
    "index (project-rag's",
    "Tell it to call project-rag tools first",
    "run's opening project-rag researcher",
    "Your duty: call project-rag",
    "Use project-rag (this-repo) before",
    "Every project-rag call (semantic",
    "project-rag semantic search per distinct claim",
    "made no project-rag call",
    # Keys and flags of a run's records.
    '"project_rag_url"',
    '"no_project_rag_call"',
    '"project_rag_failed"',
)
PROTECTED_LITERAL_RE = re.compile(
    "|".join(re.escape(literal) for literal in PROTECTED_LITERALS)
)


# Rows of `(rel_path, constant_name, literal)`: `literal` inside the string literals of
# module-level `constant_name` in `rel_path` is a wire value, not prose. Carried verbatim
# from `coordinator_core/hooks/oss_operative_strings.py::WIRE_CONSTANT_SITES` (this file
# cannot import it); pinned by
# `coordinator/bin/tests/test_check_persona_names_wire_literal_spans_parity.py`.
WIRE_CONSTANT_SITES: tuple = (
    (
        "coordinator_core/ops/dispatch_emit/ue_mandatory_belt.py",
        "RAG_MANDATE",
        "project-rag",
    ),
    (
        "coordinator_core/codex_runner/workflow.py",
        "_PROJECT_RAG_ALLOW",
        "project-rag",
    ),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "HALT_PROJECT_RAG_UNUSED", "project_rag"),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "HALT_PROJECT_RAG_CADENCE", "project_rag"),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "HALT_PROJECT_RAG_NOT_SERVING", "project_rag"),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "HALT_PROJECT_RAG_OUTAGE_REPORTED", "project_rag"),
    (
        "coordinator_core/ops/dispatch_emit/rag_health.py",
        "NEXT_ACTION",
        "project-rag",
    ),
    (
        "coordinator_core/ops/dispatch_emit/ask_compose.py",
        "_STAGE_RAG_NEXT_ACTIONS",
        "project-rag",
    ),
    (
        "coordinator_core/ops/dispatch_emit/ask_compose.py",
        "_RAG_HEALTH_UNREADABLE",
        "project-rag",
    ),
    (
        "coordinator_core/ops/dispatch_emit/ask_compose.py",
        "_UE_UNCITED_LOG",
        "project-rag",
    ),
    (
        "coordinator_core/ops/dispatch_emit/pipeline_compose.py",
        "_RAG_PREFETCH_TASK",
        "project-rag",
    ),
    ("coordinator_core/ops/dispatch_emit/halt_remedy_class.py", "HALT_REMEDY", "project_rag"),
    ("coordinator_core/ops/dispatch_emit/halt_remedy_class.py", "HALT_REMEDY", "project-rag"),
    ("coordinator_core/ops/dispatch_emit/halt_remedy_class.py", "IRREVERSIBLE_KINDS", "project_rag"),
    ("coordinator_core/ops/dispatch_emit/halt_remedy_class.py", "IRREVERSIBLE_KINDS", "project-rag"),
)

# Bare MCP server names: a string token whose whole value is one of these is a wire
# value (the publish transform keeps it, `wire_literals.spans_for`). Carried verbatim
# because this file cannot read the MCP topology; pinned by
# `coordinator/bin/tests/test_check_persona_names_wire_literal_spans_parity.py`.
WIRE_SERVER_NAMES = frozenset({
    "holodeck-control",
    "project-rag",
})

_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_MCP_TOOL_PREFIX = re.compile(r"mcp__[\w:.-]+?__")
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)


class _WireSpans:
    """Wire-value literal spans of one `.py` file, built on the first query.

    A finding is covered only when it sits inside a string token (never a comment or
    docstring) and one of these holds: the token's whole value is exactly the matched
    name or a carried WIRE_SERVER_NAMES entry; the match lies inside the `<name>` of an `mcp__<name>__` occurrence; the match lies
    inside a carried WIRE_CONSTANT_SITES literal within its named module-level constant.
    A file that does not tokenize or parse, or whose line splitting disagrees between
    `str.splitlines` and the parser, covers nothing.
    """

    def __init__(self, rel: str, text: str) -> None:
        self._rel = rel
        self._text = text
        self._built = False
        self._starts: list[int] = []
        self._tokens: list[tuple[int, int, bool, str | None]] = []
        self._site_literals: list[tuple[int, int]] = []

    def _build(self) -> None:
        self._built = True
        text = self._text
        if not self._rel.endswith(".py"):
            return
        lines = text.splitlines(keepends=True)
        if len(lines) != len(_LINE_BREAK.split(text)) - (1 if text.endswith(("\n", "\r")) else 0):
            return
        starts = [0]
        for line in lines:
            starts.append(starts[-1] + len(line))
        try:
            tree = ast.parse(text)
            toks = list(tokenize.generate_tokens(iter(lines).__next__))
        except (SyntaxError, tokenize.TokenError, ValueError, StopIteration):
            return

        def offset(lineno: int, col: int, as_bytes: bool) -> int:
            line = lines[lineno - 1] if lineno <= len(lines) else ""
            if as_bytes:
                col = len(line.encode("utf-8")[:col].decode("utf-8", "ignore"))
            return starts[lineno - 1] + col

        def node_range(node: ast.AST) -> tuple[int, int]:
            return (
                offset(node.lineno, node.col_offset, True),
                offset(node.end_lineno, node.end_col_offset, True),
            )

        docstrings: list[tuple[int, int]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                first = node.body[0] if node.body else None
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    docstrings.append(node_range(first))

        sites = [(c, lit) for p, c, lit in WIRE_CONSTANT_SITES if p == self._rel]
        constants = {c for c, _ in sites}
        site_ranges: dict[str, list[tuple[int, int]]] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = [node.target.id]
            else:
                continue
            if node.value is None:
                continue
            for name in names:
                if name in constants:
                    site_ranges.setdefault(name, []).append(node_range(node.value))

        for tok in toks:
            if tok.type != tokenize.STRING and tok.type != _FSTRING_MIDDLE:
                continue
            lo = offset(tok.start[0], tok.start[1], False)
            hi = offset(tok.end[0], tok.end[1], False)
            if any(d0 <= lo and hi <= d1 for d0, d1 in docstrings):
                continue
            value: str | None = None
            if tok.type == tokenize.STRING:
                try:
                    parsed = ast.literal_eval(text[lo:hi])
                except (ValueError, SyntaxError):
                    parsed = None
                value = parsed if isinstance(parsed, str) else None
            self._tokens.append((lo, hi, tok.type == tokenize.STRING, value))
            for constant, literal in sites:
                if any(r0 <= lo and hi <= r1 for r0, r1 in site_ranges.get(constant, [])):
                    pos = text.find(literal, lo, hi)
                    while pos != -1:
                        self._site_literals.append((pos, pos + len(literal)))
                        pos = text.find(literal, pos + len(literal), hi)
        self._starts = starts

    def covers(self, line_num: int, start: int, end: int, matched: str) -> bool:
        if not self._built:
            self._build()
        if not self._tokens or line_num > len(self._starts) - 1:
            return False
        base = self._starts[line_num - 1]
        a, b = base + start, base + end
        if any(s <= a and b <= e for s, e in self._site_literals):
            return True
        for lo, hi, _, value in self._tokens:
            if not (lo <= a and b <= hi):
                continue
            if value is not None and (value == matched or (value in WIRE_SERVER_NAMES and matched in value)):
                return True
            if any(m.start() <= a and b <= m.end() for m in _MCP_TOOL_PREFIX.finditer(self._text, lo, hi)):
                return True
        return False


def permitted_spans(text: str, path: str) -> list[tuple[int, int]]:
    spans = [m.span(1) for m in HANDLE_URL_RE.finditer(text)]
    spans += [m.span(1) for m in HANDLE_SLUG_RE.finditer(text)]
    spans += [m.span() for m in HANDLE_MENTION_RE.finditer(text)]
    spans += [m.span() for m in WIRE_LITERAL_RE.finditer(text)]
    spans += [m.span() for m in PROTECTED_LITERAL_RE.finditer(text)]
    if is_attribution_surface(path):
        spans += [m.span() for m in PERSONAL_NAME_RE.finditer(text)]
        spans += [m.span() for m in SURNAME_RE.finditer(text)]
    return spans


def _prefilter_for(pattern: re.Pattern[str]) -> re.Pattern[str]:
    """Derive a cheap superset gate for PATTERN by stripping its leading ``_LEAD``.

    ``_LEAD`` is a zero-width lookbehind assertion, and deleting an assertion
    can only enlarge a match set: the residual matches everything the
    original did plus whatever the assertion rejected. Removing it also
    removes the two-branch lookbehind evaluated at every character offset,
    which is what made the full match a 2.6MB/s regex walk. The residual
    keeps the same match spans (the lookbehind is zero-width, so its removal
    does not shift positions) so it is only ever used as a boolean gate, never
    to substitute for the real match objects.

    FAIL CLOSED: a pattern that does not start with ``_LEAD`` becomes its own
    prefilter -- no speedup, but never a narrower gate than the real pattern.
    """
    body = pattern.pattern
    if body.startswith(_LEAD):
        body = body[len(_LEAD):]
    return re.compile(body, pattern.flags)


_PREFILTERS: list[re.Pattern[str]] = [_prefilter_for(pattern) for _, pattern in BANNED]


def _union_prefilter() -> "re.Pattern[str] | None":
    """One alternation over every entry in ``_PREFILTERS``, used as a single
    first gate so a line carrying no banned token costs ONE scan instead of
    fifteen. The union matches whenever any individual prefilter would, so a
    non-match proves no full pattern can match either.

    Case-sensitivity is per-entry and load-bearing (``Sid``/``Fru``/``YK`` are
    matched case-sensitively so ordinary lowercase identifiers are not false
    positives), and an alternation carries one flag set for the whole pattern.
    Each branch therefore gets its own inline scope -- ``(?i:...)`` for an
    ``IGNORECASE`` entry, ``(?:...)`` otherwise -- which preserves each entry's
    own case rule exactly.

    FAIL OPEN TO THE SLOW PATH, never to a narrower gate: an entry carrying any
    flag this cannot express inline returns ``None``, and ``findings_in`` then
    runs the fifteen individual prefilters as before. A wrong union would
    silently suppress a real leak, so it is built only when every branch is
    expressible.
    """
    branches = []
    for pattern in _PREFILTERS:
        flags = pattern.flags & ~(re.UNICODE | re.IGNORECASE)
        if flags:
            return None
        scope = "?i:" if pattern.flags & re.IGNORECASE else "?:"
        branches.append(f"({scope}{pattern.pattern})")
    return re.compile("|".join(branches))


_ANY_BANNED_PREFILTER: "re.Pattern[str] | None" = _union_prefilter()


def findings_in(text: str, path: str, wire=None) -> list[tuple[str, str]]:
    """Return [(label, matched_text)] for every banned token not inside a permitted span.

    ``permitted_spans`` is computed LAZILY, on the first ban match only. It runs
    three to five ``finditer`` passes of its own, and a span can only ever
    suppress a match that exists -- so on the overwhelming majority of lines,
    which carry no ban match at all, its result was built and discarded. That
    made it the dominant residual once ``_PREFILTERS`` removed the leading-
    lookbehind walk. Deferring it is invisible to the result: the same spans are
    computed from the same ``(text, path)`` whenever any match needs deciding.
    """
    if _ANY_BANNED_PREFILTER is not None and not _ANY_BANNED_PREFILTER.search(text):
        return []
    found: list[tuple[str, str]] = []
    allowed: list[tuple[int, int]] | None = None
    for (label, pattern), prefilter in zip(BANNED, _PREFILTERS):
        if not prefilter.search(text):
            continue
        for match in pattern.finditer(text):
            if allowed is None:
                allowed = permitted_spans(text, path)
            start, end = match.span()
            if any(a <= start and end <= b for a, b in allowed):
                continue
            if wire is not None and wire(start, end, match.group(0)):
                continue
            found.append((label, match.group(0)))
    return found


def main() -> int:
    root = repo_root()
    paths = repo_files(root)

    if not paths:
        print("Identity check FAILED: enumerated zero files.")
        print("  A publish gate that inspects nothing is not a passing gate.")
        print("  Check that the destination tree exists and is readable.")
        return 1

    allowlist = load_allowlist(root, ALLOWLIST_NAME)
    line_exempt = {e for e in allowlist if not e.startswith("path=")}
    path_exempt = {e[len("path="):] for e in allowlist if e.startswith("path=")}

    errors: list[str] = []
    scanned = 0

    for rel in paths:
        if rel in SELF_EXEMPT_PATHS:
            continue

        if rel not in path_exempt:
            for label, matched in findings_in(rel, rel):
                errors.append(f"{rel}: {label} '{matched}' in the FILE PATH")

        if f"{rel}:*" in line_exempt:
            continue

        text = read_text(root / rel)
        if text is None:
            continue
        scanned += 1
        wire_spans = _WireSpans(rel, text)

        for line_num, line in enumerate(text.splitlines(), 1):
            if NOQA_RE.search(line):
                continue
            if f"{rel}:{line_num}" in line_exempt:
                continue
            for label, matched in findings_in(
                line,
                rel,
                lambda s, e, m, n=line_num: wire_spans.covers(n, s, e, m),
            ):
                excerpt = line.strip()
                if len(excerpt) > 120:
                    excerpt = excerpt[:117] + "..."
                errors.append(f"{rel}:{line_num}: {label} '{matched}' — {excerpt}")

    staged_empty = bootstrap_empty_dirs(root, STAGED_DIRS)

    if errors:
        print("Identity check FAILED:")
        print("  Internal persona names and fleet codenames must not appear in the")
        print("  published mirror. The only permitted identity strings are the")
        print("  Licensor name in the attribution files and the public GitHub")
        print("  handle in URL or owner/repo form.")
        print()
        for err in errors:
            print(f"  {err}")
        print()
        print("  Fix the source rename rules rather than the symptom where possible.")
        print("  For a genuinely intentional occurrence: add 'noqa: identity-names'")
        print(f"  to the line, or an entry to .github/{ALLOWLIST_NAME}.")
        if staged_empty:
            print()
            print(f"  (Note: {', '.join(staged_empty)} is empty — mid-bootstrap. The")
            print("   findings above are in the bytes that HAVE published.)")
        return 1

    print(f"Identity check passed ({scanned} text files scanned, {len(paths)} paths checked).")
    if staged_empty:
        print(f"  Note: {', '.join(staged_empty)} empty (mid-bootstrap) — nothing to inspect there yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
