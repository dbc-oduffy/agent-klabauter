"""
coordinator_core.ops.query_completions — Port of: query-completions.sh
(DoE b5a4192c, 2026-07-20) (DOE-PORT R1, variant #1 — direct-import trampoline, no registered op).

Purpose: thin CLI wrapper over the native records-query seam
(``coordinator_core.ops.ceremony.records_query.query_records``) with
``record_type="completion"`` pre-set.

Node-subprocess retirement: this module originally shelled out to the co-located
DoE ``query-records.js`` (``subprocess.run([*resolve_launchable(...), "--type",
"completion", *argv])``, inheriting stdout). It now calls ``ceremony.records_query
.query_records`` in-process — no ``node`` binary, no subprocess spawn, no
``resolve_launchable``/``_script_dir`` co-location lookup. Only the flag surface
supported is ``--since``, ``--where``, ``--sort``, ``--limit``, ``--format``,
``--root``, and the bare ``--unreleased`` (keeps only records whose file name no
release index lists, via ``release_index.released_names``; runs before ``--limit``).
``--older-than`` was listed in the bash oracle's usage banner but is
NOT implemented by the native seam (``ceremony.records_query``'s own
negative-spec) — passing it fails loud instead of silently behaving differently.

Output parity:
    - ``--format json`` emits the bare ``json.dumps(records, indent=2)`` array
      shape, matching query-records.js's ``JSON.stringify(records, null, 2)``
      (bin/query-records.js:1601-1603).
    - ``--format paths`` emits one repo-relative path per line
      (bin/query-records.js:1604).
    - default (``markdown-list``) renders natively via the same completion-type
      display format query-records.js's ``TYPE_DISPLAY.completion`` uses
      (bin/query-records.js:307-340, completion entry at :314): ``- **{title}**
      [{nature}] (chain: {chain|'none'}) — {commits joined, or 'no-commit'}``.
    - default ``--limit`` is 50 when the flag is omitted, matching
      query-records.js's ``parseArgs`` default (bin/query-records.js:525) — NOT the
      seam's own unlimited (``limit=0``) default. ``--limit 0`` is passed through
      as "unlimited", matching the oracle's ``opts.limit && opts.limit > 0`` guard
      (0 is falsy in JS, so an explicit 0 also disables the cap there).

Spec backlink: docs/plans/2026-05-19-completion-log-phase1-foundational-loop.md § Chunk 2

Negative-spec:
    - Does NOT implement ``--older-than`` -- the native seam this module calls
      does not support it (see ``coordinator_core.ops.ceremony.records_query``'s
      own negative-spec); a user passing it gets a fail-loud stderr message and
      exit code 1. ``--sort`` is passed through to the seam's ``sort``; this
      module never sorts itself.
    - Does NOT implement ``--unattached``/``--fleet``/synthetic types -- out of
      scope, ``record_type`` is hard-pinned to ``"completion"``.
    - Does NOT reproduce query-records.js's end-of-run ``_printSkippedSummary()``
      stderr line (a batch parse-failure count across the whole collected set) --
      the native seam surfaces per-file parse failures individually (or a single
      collect-error fail-open note), not a trailing summary count. Low-risk
      cosmetic gap, not a correctness difference.
    - Only inspects argv[0] for the ``--help``/``-h`` intercept, matching the bash
      oracle's ``[[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]`` guard (index 0
      only) -- ``-h``/``--help`` anywhere else in the argument list is parsed as a
      (now-unsupported) ordinary flag, same position-sensitivity as before.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, List, Optional

from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.ops.ceremony.records_query import query_records
from coordinator_core.ops.release_index import released_names
from coordinator_core.win_portability import no_console_creationflags

_HELP_TEXT = """query-completions.sh — Query completion-log entries.

Native reader over completion-log entries (record_type="completion"); no longer
forwards to query-records.js.

Usage:
  query-completions.sh [--since <date>] [--where "<expr>"]
                       [--sort <field>|-<field>]
                       [--limit N] [--root <path>] [--fields a,b] [--unreleased]
                       [--format markdown-list|json|paths]

Examples:
  query-completions --since 7d --unreleased
  query-completions.sh --since 7d
  query-completions.sh --where "status=pending-release"
  query-completions.sh --since 2026-05-01 --format json

--unreleased drops entries no release index (archive/releases/) lists; it filters before --limit.
--sort orders before --limit; a leading '-' sorts descending (newest first for -created).
Unsupported (fails loud, does not silently differ): --older-than.
Default --limit is 50 when omitted; pass --limit 0 for unlimited.
"""

_BARE_FLAGS = {"--unreleased"}
_SUPPORTED_FLAGS = {"--since", "--where", "--sort", "--limit", "--format", "--root", "--fields"} | _BARE_FLAGS
MAX_STDOUT_BYTES = 16384


def _project(records: List[dict], fields: Optional[str]) -> List[dict]:
    """`records` reduced to the comma-separated `fields` (an absent field is omitted); unchanged when `fields` is None."""
    if not fields:
        return records
    keep = [name.strip() for name in fields.split(",") if name.strip()]
    return [{name: record[name] for name in keep if name in record} for record in records]


def _fit_json(records: List[dict]) -> str:
    """The JSON array of the leading `records` that fit MAX_STDOUT_BYTES; a stderr note names the cut."""
    shown = len(records)
    output = json.dumps(records, indent=2)
    while shown > 0 and len(output.encode("utf-8")) > MAX_STDOUT_BYTES:
        shown //= 2
        output = json.dumps(records[:shown], indent=2)
    if shown < len(records):
        sys.stderr.write(
            f"query-completions: {shown} of {len(records)} records shown (cap {MAX_STDOUT_BYTES} bytes); "
            "narrow with --limit, --where or --fields.\n"
        )
    return output
_UNSUPPORTED_FLAGS = {"--older-than"}
_VALID_FORMATS = ("markdown-list", "json", "paths")
_DEFAULT_LIMIT = 50

_MISSING = object()


def _js_field(fm: dict, key: str) -> str:
    """Render ``fm[key]`` the way a JS template literal (``${fm.key}``) would.

    A missing key stringifies as ``"undefined"``; a present-but-``None`` value
    stringifies as ``"null"`` -- distinguishing YAML-absent from YAML-null the
    same way JS distinguishes ``undefined`` from ``null``, for byte parity with
    query-records.js's ``TYPE_DISPLAY.completion`` (bin/query-records.js:314).
    """
    val = fm.get(key, _MISSING)
    if val is _MISSING:
        return "undefined"
    if val is None:
        return "null"
    return str(val)


def _format_commits(commits: Any) -> str:
    """Renders a completion record's ``commits`` frontmatter for display.

    EVERY ENTRY IS COERCED WITH ``str()``, and the reason is a live crash, not
    tidiness: a short SHA that happens to be all digits (``1234567``) is parsed
    by YAML as an INT, and ``", ".join`` then raises ``TypeError: sequence item
    0: expected str instance, int found``. `/workstream-complete`'s mandatory
    LoE gate calls this formatter, so a display concern took down a gate --
    reported by example-retrieval-repo-em (`cross-repo/archive/2026-08-16-example-retrieval-repo-em-
    ceremony-cli-defects-found-running-workweek-complete.md` § 1), who quoted
    their own offending value at their `f3615dd0a` and confirmed it was the
    only instance in their corpus. Their framing is the one this fixes on:
    "the formatter should not be able to crash a ceremony on a display
    concern", independently of whether producers also start quoting.

    NOT NARROWED TO ints. Coercing only the int case would leave the same crash
    one YAML scalar away -- a bare ``yes`` is a bool, an unquoted ``1.2e3``-
    shaped abbreviation is a float, and a nested list is neither. `str()` is
    total, and this function's whole contract is display.

    A non-list ``commits`` (a bare scalar where a list was meant, which the
    schema does not forbid) renders as that one value rather than being
    iterated CHARACTER BY CHARACTER, which is what a bare ``", ".join`` on a
    string does -- a silent wrong answer, and the failure mode most likely to
    survive review because it does not raise. Empty/absent stays
    ``"no-commit"``, unchanged: `bin/query-records.js:314`'s own
    ``commits.join(', ')|'no-commit'`` behaviour, which this is a native port
    of.
    """
    if not commits:
        return "no-commit"
    # `str` only, not `(str, bytes)` (review: overengineering-reviewer,
    # finding #7): `commits` arrives from `parse_frontmatter`'s YAML load,
    # which never deserialises a scalar to `bytes` -- this function's own
    # total-coercion argument above already covers a `bytes` value correctly
    # via the final `str(c)`/`str(commits)` fallback. The `str` guard here
    # exists only to stop a bare string being iterated CHARACTER BY
    # CHARACTER by `", ".join` below.
    if isinstance(commits, str):
        return commits
    if not isinstance(commits, (list, tuple)):
        return str(commits)
    return ", ".join(str(c) for c in commits)


def _format_completion_markdown(records: list) -> str:
    """Native port of ``TYPE_DISPLAY.completion`` (bin/query-records.js:314).

    ``- **{title}** [{nature}] (chain: {chain|'none'}) — {commits.join(', ')|'no-commit'}``
    """
    lines = []
    for rec in records:
        fm = rec["frontmatter"]
        title = _js_field(fm, "title")
        nature = _js_field(fm, "nature")
        chain = fm.get("chain") or "none"
        commits_str = _format_commits(fm.get("commits"))
        lines.append(f"- **{title}** [{nature}] (chain: {chain}) — {commits_str}")
    return "\n".join(lines)


def _parse_args(argv: List[str]) -> dict:
    normalized: List[str] = []
    for a in argv:
        if a.startswith("--") and "=" in a:
            k, v = a.split("=", 1)
            normalized.extend([k, v])
        else:
            normalized.append(a)

    opts = {
        "since": None,
        "where": None,
        "sort": None,
        "limit": str(_DEFAULT_LIMIT),
        "format": "markdown-list",
        "root": None,
        "fields": None,
        "unreleased": False,
    }
    i = 0
    while i < len(normalized):
        flag = normalized[i]
        if flag in _BARE_FLAGS:
            opts[flag[2:]] = True
            i += 1
            continue
        if flag in _UNSUPPORTED_FLAGS:
            raise ValueError(
                f"{flag} is not supported by the native records reader "
                f"(query-records.js's --older-than has no seam equivalent yet). "
                f"Supported flags: {', '.join(sorted(_SUPPORTED_FLAGS))}."
            )
        if flag not in _SUPPORTED_FLAGS:
            raise ValueError(
                f"unknown flag: {flag}. Supported flags: {', '.join(sorted(_SUPPORTED_FLAGS))}."
            )
        i += 1
        if i >= len(normalized):
            raise ValueError(f"{flag} requires a value.")
        opts[flag[2:].replace("-", "_")] = normalized[i]
        i += 1

    if opts["format"] not in _VALID_FORMATS:
        raise ValueError(f"invalid --format {opts['format']!r}. Valid: {', '.join(_VALID_FORMATS)}.")

    try:
        opts["limit"] = int(opts["limit"])
    except ValueError as exc:
        raise ValueError(f"invalid --limit {opts['limit']!r}: must be an integer.") from exc

    return opts


def _detect_root(specified: Optional[str]) -> Path:
    if specified:
        return Path(specified).resolve()
    top = show_toplevel()
    if not top:
        return Path.cwd()
    return Path(top)


def main(argv: List[str]) -> int:
    if argv and argv[0] in ("--help", "-h"):
        sys.stdout.write(_HELP_TEXT)
        return 0

    try:
        opts = _parse_args(argv)
    except ValueError as exc:
        sys.stderr.write(f"query-completions: {exc}\n")
        return 1

    root = _detect_root(opts["root"])

    unreleased = opts["unreleased"]
    try:
        records = query_records(
            "completion",
            root,
            where=opts["where"],
            since=opts["since"],
            sort=opts["sort"],
            limit=0 if unreleased else opts["limit"],
        )
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    if unreleased:
        released = released_names(root)
        records = [r for r in records if r["path"].rpartition("/")[2] not in released]
        if opts["limit"] > 0:
            records = records[: opts["limit"]]

    if opts["format"] == "json":
        output = _fit_json(_project(records, opts["fields"]))
    elif opts["format"] == "paths":
        output = "\n".join(r["path"] for r in records)
    else:
        output = _format_completion_markdown(records)

    if output:
        sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
