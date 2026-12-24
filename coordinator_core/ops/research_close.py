"""
coordinator_core.ops.research_close â€” JSON-RPC "research.close" op.

Purpose: closes a research run by tier. Scouts first concatenates the run's ``digest-*.md``
files, then a ``## Grounding`` section holding ``grounding.md`` when it has text, into
``<scratch_dir>/digest.md`` and archives that as its only output (``probe-*.md`` and
``grounding.md`` are never archived separately). Every tier
copies the run's declared final outputs into the run dir
``docs/research/<topic>/<YYYY-MM-DD>-<run-slug>/`` (``_research_layout``: ``synthesis.md`` and
scouts' ``digest.md`` land at ``synthesis.md``, ``verdict.md`` at ``verdict.md``, every other
output, segment dirs included, under ``outputs/<scratch-relative path>``) and makes exactly one
``commit_paths`` call over the copied paths plus the trail record ``<run dir>/trail.yaml``
(built by ``_research_trail``). The run slug is ``topic_slug`` lowercased, non-``[a-z0-9]``
runs folded to ``-``; ``<run dir>/workdir/`` is the run's scratch home, never created here.

Params: ``scratch_dir`` (absolute), ``tier`` (scouts|corpus|unblock; legacy ``deep`` reads as unblock), ``run_id``,
``topic_slug`` (both safe single path segments), ``topic`` (optional, a valid
``_research_layout.TOPIC_RE`` topic; absent, the folded ``topic_slug`` when valid, else ``misc``), ``value_class`` (optional, in
``rc.VALUE_CLASSES``, default ``tier``), ``sizing`` (optional repo-relative path named in the
record; it must exist on disk, else the close is refused before any copy or commit, and it
lands in the same commit as the trail record; the close removes its ``research`` block first
(``_research_sizing.drop_research_block``) so the sizing reads as a build sizing, and the reply
carries ``research_block_dropped``; a single-run, non-spike close first stamps met the open rows the
sizing says its research answers (``research_build_split.research_answered_row_ids``), in the same
commit; the drop also happens while register rows are open (the reply
is then ``criterion_not_met`` and its ``next_action.fire`` starts the build, never the closed research;
no held sibling build is released, the fire is its one start); an inconclusive spike keeps the block; a refused commit restores the pre-drop bytes; ``met_by`` (optional ``{row id: sha}``, needs ``sizing``) closes those register rows against a landed commit that delivers them, such as a hand-promoted corpus page, before the open-row check: each sha must be HEAD or an ancestor (else refused, nothing written), the row is stamped met, wired and ``<run_id>@<sha>``), ``outputs`` (optional list of
scratch-relative file paths; default is every regular file directly in scratch_dir and
directly in each ``segment_dirs`` subdirectory), ``segment_dirs`` (optional safe single
path segments: a multi-pipeline run writes every segment after the first under
``<scratch_dir>/<pipeline>/``, archived at the same relative path), ``local_root``
(optional, absolute: a local-only run archives to ``<local_root>/<topic>/<YYYY-MM-DD>-<run-slug>/``
outside every git checkout and commits only its in-repo ``<run dir>/trail.yaml``, which carries no
paths and no content; the reply's ``claims_out`` is the ``claims-emit --out`` stem there), ``require_claims`` (optional list of non-empty scratch-relative paths, each of
which must hold a non-empty JSON array; otherwise the close is refused with
``deliverable: false`` before any copy or commit), ``halted_segments`` (optional list of safe
path segments naming pipelines whose leg halted: an entry that is also in ``segment_dirs``
has its ``require_claims`` entries dropped and may have no dir; an entry outside
``segment_dirs`` is only echoed; the reply carries the list, success and refusal alike; the
Example-retrieval-repo-use gate also receives it with ``segment_dirs`` (as passed, even for scouts) and ``scratch_dir``, and excuses a
gated agent whose launch prompt names only halted segments), ``require_grounding`` (optional bool,
scouts only, default false: true refuses the close with ``deliverable: false`` before any write
when ``grounding.md`` is absent or whitespace-only). A scouts ``grounding.md`` that has text is
always enforced, with or without the param: an ungrounded or contradicted claim, an invented
contradiction ruling (``real`` and ``dismissed`` rulings never refuse), a digest with no
section, or no graded claim refuses the close
(``_research_grounding.grounding_problems``). When such a refusal finds a ``digest-*.md`` newer
than ``grounding.md``, the error says so and the reply carries ``next_action`` naming
``research.reground``. An ``invented`` ruling graded under an older or unrecorded grader version
(a carry whose ``grader`` is not current, or a carried bare-string or older-version ``invented``
ruling) refuses the same way with that remedy. With a ``grounding.carry.json`` the enforced report is the merged one
(carried sections for digests unchanged since ``grounding.basis.json``; a carried ruling counts
only while the digest text it judged is unchanged), and with a basis the
newer-digest check compares content, not mtimes; an unreadable carry or basis file refuses the close.
Only a named segment is excused: a root-level ``require_claims`` entry has no segment prefix
and is never excused (the research route puts ``nlm-preflight`` ahead of notebooklm, so the
root never holds notebooklm's claims).
``require_outputs`` (optional list of non-empty scratch-relative paths, each a non-empty regular
file; otherwise the close is refused with ``deliverable: false`` before any copy or commit).
Unlike ``require_claims``, a halted segment never excuses an entry: the file is the run's
deliverable.
``require_segment_outputs`` (optional list of non-empty scratch-relative paths, each a non-empty
regular file; refused like ``require_outputs``): a ``<seg>/<file>`` entry whose ``<seg>`` is in both
``halted_segments`` and ``segment_dirs`` is excused, as for ``require_claims``; a root entry is
never excused.

Before any copy, every output is scanned for secret-shaped values (a run can read a
third-party tree that commits credentials); a hit refuses the close naming file, line and
pattern, never the value. Before any copy, untracked files under ``docs/research/`` written
since the run began and outside the run dir are partitioned by ``claim_index.commit_set`` (the
caller's ``session_id`` param, else the ambient session): those this session solely claims, and that
sit outside any run's ``<topic>/<date>-<slug>`` dir, are listed as ``strays`` on the success reply;
every other one is listed as ``peer_files``. Neither refuses the close, and neither is committed,
moved or deleted.

A re-run whose ``scratch_dir`` is gone or not passed, for a run whose trail is on disk and whose
close commit is at HEAD, replies ``reclosed: true`` with that sha and writes nothing.

Idempotency: a re-run whose destination dir already holds byte-equal copies of every
output and the identical trail record returns the sha of the commit that landed them (found
by walking HEAD for the close subject); when no such commit is found, missing files are
written and the commit is made. A destination file or trail record holding different bytes
is refused, never overwritten, except a trail record the new one extends (same keys, old paths a
subset of the new, count not smaller): a re-close after adding outputs extends and commits the
record. A different run id closing the same topic_slug on the same day, whose derived run dir's
trail names another run, files under the next free ``<date>-<slug>-v2``, ``-v3`` ... dir with its
own trail; the first run's dir is untouched. A run id whose trail already sits at another path
(a later-day run dir, or the legacy ``docs/research/trail/<run_id>.yaml``,
found by ``_research_trail.locate_trail``) is refused.

Deferral wording (a rulings-gate ``deferred`` or ``unnamed`` location) never refuses the close: each
becomes a flag ``{file, line, phrase, text}`` on the reply (``deferral_flags``, success and refusal
alike) and in ``trail.yaml`` (a local-only trail holds ``deferral_flag_count`` only). Only a
contradicted PM ruling or a PM-citation defect refuses (``rulings_refused``). The gate reads the
reports and the paths named in ``outputs``, never a run's working files (``_acted_on``).

Permanent runs: a sizing whose ``research.permanence`` is ``permanent`` (or a landed trail carrying
``promote_requested: true``) needs an audience; before any write the audience's root is resolved
through ``_research_roots.Roots.permanent_for``, and an undeclared root, an unreadable declaration
or a missing audience refuses the close (``research roots refused: ...`` naming the key) with the
sizing byte-identical and nothing committed. After the close commit,
``research_promote_out.promote_landed(worktree, run_id, "research.close", session_id)`` lands the
run in that root with ``provenance.yaml`` and the reply carries ``promoted`` (``sha``, ``target``,
``source_sha``); no embedding or reindex call is made. A promotion failure replies ``exit_code`` 1,
``ok`` false, ``committed`` true, the close commit as ``sha`` and under ``committed_close``, and the cause under
``promote_error``; a re-run promotes without re-committing the close.

``group_runs`` (optional list of safe run ids, must include ``run_id``; per-group research fan-out):
with a ``sizing``, the research block is dropped after this run's trail is written and only when
every listed sibling's trail file (run-dir or legacy path) is on disk; otherwise the sizing is left untouched and the reply
carries ``research_block: "kept (<n> of <m> groups closed)"``. A sibling counts closed by its trail
file, not its landed commit. Absent ``group_runs`` the drop precedes the trail write.

Negative-spec:
  - Never calls ``ceremony.scoped_git_commit`` or ``run_commit_pipeline``; one
    ``commit_paths`` call or none.
  - Zero spawns on the clean path; one (``hash_worktree_blobs_via_spawn``) only on a
    CRLF-pinned path.
  - A missing output or a missing/escaping ``sizing`` is a structured refusal before any copy
    or commit; the sizing, minus its research block, rides the same single ``commit_paths`` call.
  - A refused close leaves the sizing byte-identical.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import posixpath
import re
from collections.abc import Iterable
from functools import partial
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Optional
from urllib.parse import unquote

from coordinator_core.git import commit_walk
from coordinator_core.git.commit import (
    CommitRefused,
    FilterUnsupported,
    NothingToCommit,
    commit_paths,
    hash_worktree_blobs_via_spawn,
)
from coordinator_core.git.commit_trailers import apply_missing_trailers
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_index import IndexParseError, parse_index_stat
from coordinator_core.git.git_state import head_sha
from coordinator_core.git.index_write import IndexStaleAfterCommit, IndexWriteError
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import MutateAbort
from coordinator_core.ops import _research_contract as rc
from coordinator_core.ops import _research_grounding
from coordinator_core.ops import _research_layout as layout
from coordinator_core.ops import _research_roots
from coordinator_core.ops import _research_trail
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops._research_sizing import ResearchSizingRefused, drop_research_block
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.repo_relative_text import relativize_text
from coordinator_core.session import claim_index
from coordinator_core.session import record_homes

_RESEARCH_DIR = Path("docs") / "research"
_WALK_LIMIT = 200
_MET_BY_WALK_LIMIT = 5000

# These recorded recoveries predate the answer and required-output format.
_LEGACY_EVIDENCE = {
    "ask-20261129T231613-436eba": "300f0bb68884b55a2803a9f9fd7aea8ea8b18d77",
    "ask-20261130T000912-146985": "b5eb77965befe94340ef02d9c4bd598d9cc7e61e",
}

#: Secret-shaped values, by provider format or by an assignment to a secret-named key whose
#: value mixes letters and digits. Names only: a doc that records a key's NAME passes.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("OpenAI/Anthropic key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{32,}")),
    (
        "secret-named assignment",
        re.compile(
            r"(?i)\b[\w.-]*(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
            r"[\w.-]*[\"']?\s*[:=]\s*[\"']?(?=[A-Za-z0-9/+_-]*\d)(?=[A-Za-z0-9/+_-]*[A-Za-z])"
            r"[A-Za-z0-9/+_-]{16,}"
        ),
    ),
)


def _err(error: str, **extra) -> dict:
    out = {"exit_code": 1, "committed": False, "error": error}
    out.update(extra)
    return out


def _open_rows_fact(rows: list) -> str:
    return f"research landed; requirement rows still open: {', '.join(r['id'] for r in rows)}"


def _blocking(what: str) -> str:
    return f"- **ungrounded** {what}"


def _json_file(path: Path, kind: type) -> tuple[Optional[object], Optional[str]]:
    """``(None, None)`` when absent; ``(value, None)`` when it parses to ``kind``; else ``(None, blocking line)``. Twin of research_reground._load_json."""
    if not path.is_file():
        return None, None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, _blocking(f"{path.name} unreadable: {exc.__class__.__name__}")
    if not isinstance(value, kind):
        return None, _blocking(f"{path.name} is not a JSON {kind.__name__}")
    return value, None


def _read_digests(scratch: Path) -> tuple[Optional[dict], Optional[str]]:
    """``{name: text}`` of the current ``digest-*.md``; an unreadable digest is a blocking line."""
    try:
        return {
            p.name: p.read_text(encoding="utf-8")
            for p in sorted(scratch.glob("digest-*.md")) if p.is_file()
        }, None
    except (OSError, UnicodeDecodeError) as exc:
        return None, _blocking(f"a digest is unreadable: {exc.__class__.__name__}")


def _digests_since_basis(scratch: Path, basis: dict) -> tuple[Optional[dict], Optional[str]]:
    """``changed_digests`` of the current ``digest-*.md`` against ``basis``; an unreadable digest is a blocking line."""
    current, bad = _read_digests(scratch)
    if bad:
        return None, bad
    return _research_grounding.changed_digests(basis, current), None


def _grounding_state(scratch: Path) -> tuple[str, Optional[dict]]:
    """``(enforced report, carry)``; the report is "" when absent or whitespace-only, the carry is None when absent or unreadable.

    With a ``grounding.carry.json`` the report is the merged one (``effective_report``): carried
    sections for digests unchanged since ``grounding.basis.json``, fresh sections for the rest. A
    carried ruling counts only while every digest it judged is on disk with the sha it was keyed
    to and it was graded under the current grader; ``invented`` refuses and ``real`` and
    ``dismissed`` never do. An unreadable report, carry file, basis file or digest yields a
    blocking ungrounded line so it refuses the close instead of passing unchecked."""
    path = scratch / _research_grounding.GROUNDING_REPORT
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except (OSError, UnicodeDecodeError) as exc:
        return _blocking(f"{_research_grounding.GROUNDING_REPORT} unreadable: {exc.__class__.__name__}"), None
    basis, bad = _json_file(scratch / _research_grounding.BASIS_FILE, dict)
    if bad:
        return bad, None
    carry, bad = _json_file(scratch / _research_grounding.CARRY_FILE, dict)
    if bad:
        return bad, None
    if carry is not None:
        digests, bad = _read_digests(scratch)
        if bad:
            return bad, carry
        changed = _research_grounding.changed_digests(basis, digests) if basis is not None else {}
        current = {n: _research_grounding.digest_sha(t) for n, t in digests.items()}
        text = _research_grounding.effective_report(text, carry, set(changed), current)
    return (text if text.strip() else ""), carry


def _grounding_text(scratch: Path) -> str:
    """The report the close enforces, or "" when absent or whitespace-only; see ``_grounding_state``."""
    return _grounding_state(scratch)[0]


def _stale_carried_invented(carry: Optional[dict]) -> bool:
    """True iff the carry holds an ``invented`` ruling that is a bare string or graded under another grader version.

    Deliberately ignores whether the judged digest has since changed: such a ruling cannot be
    trusted or dropped silently, so the close refuses with the reground remedy.
    """
    rulings = (carry or {}).get("rulings")
    for r in rulings if isinstance(rulings, list) else []:
        if isinstance(r, dict) and r.get("grader") == _research_grounding.GRADER_VERSION:
            continue
        line = r.get("line") if isinstance(r, dict) else r
        # _verdict is the package-internal verdict parser shared by the research ops.
        if isinstance(line, str) and _research_grounding._verdict(line.lstrip()) == "invented":
            return True
    return False


def _grounding_predates_a_digest(scratch: Path) -> bool:
    """True when the grading is stale against a ``digest-*.md``.

    With a ``grounding.basis.json`` it is true iff some digest's content differs from the basis; a
    touched-but-unchanged digest is current. Without one it is today's mtime comparison. An
    unreadable or unstatable file is False."""
    basis, _ = _json_file(scratch / _research_grounding.BASIS_FILE, dict)
    if basis is not None:
        changed, bad = _digests_since_basis(scratch, basis)
        return not bad and bool(changed)
    try:
        grounded = (scratch / _research_grounding.GROUNDING_REPORT).stat().st_mtime
        digests = [p.stat().st_mtime for p in scratch.glob("digest-*.md") if p.is_file()]
    except OSError:
        return False
    return _research_grounding.grounding_predates_digest(grounded, digests)


def _build_digest(scratch: Path) -> Optional[str]:
    """Concatenate ``digest-*.md`` (then a ``## Grounding`` section when ``grounding.md`` holds
    text) into ``scratch/digest.md``; an error string when no digest exists."""
    digests = sorted(p for p in scratch.glob("digest-*.md") if p.is_file())
    if not digests:
        return f"no digest-*.md under {str(scratch)!r}"
    body = "\n\n".join(p.read_text(encoding="utf-8").rstrip("\n") for p in digests)
    grounding = _grounding_text(scratch)
    if grounding:
        body += "\n\n## Grounding\n\n" + grounding.rstrip("\n")
    body += "\n"
    (scratch / "digest.md").write_text(body, encoding="utf-8", newline="\n")
    return None


def _answer_from_scout_digests(worktree: Path, scratch: Path, sizing_rel: str, value_class: Optional[str]) -> None:
    """Rewrite a scouts split child's ``digest.md`` (archived as ``synthesis.md``) into the answer contract.

    trap: scouts write one ``digest-<question slug>.md`` per question under headings of their own choosing;
    the split's answer contract wants ``## <question>`` plus ``Evidence:``. When the digests do not already
    carry every question heading, each question's section wraps its digest (headings demoted below ``##``)
    and cites it; a question with no digest of that slug leaves the digest untouched, so the verifier refuses.
    """
    from coordinator_core.ops.dispatch_emit.research_build_split import research_answer_headings
    from coordinator_core.ops.dispatch_emit.research_emit import _slug

    digest = scratch / "digest.md"
    try:
        research = _research_contract(_yaml_mapping((worktree / sizing_rel).read_bytes()), value_class)
    except (ResearchEvidenceRefused, OSError):
        return
    if not digest.is_file() or research.get("value_class") == rc.SPIKE_CLASS:
        return
    headings = research_answer_headings(research)
    present = {" ".join(m.split()) for m in re.findall(r"(?m)^ {0,3}##[ \t]+(.*?)[ \t]*$", digest.read_text(encoding="utf-8"))}
    if all(h in present for h in headings):
        return
    raw = research.get("questions") or ()
    texts = [q.get("text") if isinstance(q, dict) else q for q in raw]
    by_heading = {" ".join(str(t).split()): str(t) for t in texts if isinstance(t, str)}
    sections = []
    for heading in headings:
        source = by_heading.get(heading)
        path = scratch / f"digest-{_slug(source)}.md" if source else None
        if path is None or not path.is_file():
            return
        body = re.sub(r"(?m)^( {0,3})(#{1,6})(?=[ \t])", lambda m: m[1] + "##" + m[2], path.read_text(encoding="utf-8")).rstrip("\n")
        sections.append(f"## {heading}\n\n{body}\n\nEvidence: outputs/{path.name}")
    text = "\n\n".join(sections)
    grounding = _grounding_text(scratch)
    if grounding:
        text += "\n\n## Grounding\n\n" + grounding.rstrip("\n")
    digest.write_text(text + "\n", encoding="utf-8", newline="\n")


def _resolve_outputs(
    scratch: Path, outputs: Optional[list], segment_dirs: list[str],
    halted: frozenset = frozenset(),
) -> tuple[list[Path], Optional[str]]:
    if outputs is None:
        found = sorted(p for p in scratch.iterdir() if p.is_file())
        segment_files: list[Path] = []
        for name in segment_dirs:
            seg = scratch / name
            if not seg.is_dir():
                if name in halted:
                    continue
                return [], f"segment output dir missing: {name!r}"
            segment_files.extend(sorted(p for p in seg.iterdir() if p.is_file()))
        # A segmented run whose segments yielded nothing (every leg halted) has no source: root
        # strays alone never make a deliverable.
        if segment_dirs and not segment_files:
            return [], f"no output files under any segment dir of {str(scratch)!r}: {segment_dirs!r}"
        found.extend(segment_files)
        nested = scratch / "outputs"
        if "outputs" not in segment_dirs and nested.is_dir():
            found.extend(sorted(p for p in nested.iterdir() if p.is_file()))
        if not found:
            return [], f"no output files directly under {str(scratch)!r}"
        return found, None
    resolved: list[Path] = []
    for rel in outputs:
        if not isinstance(rel, str) or not rel:
            return [], f"outputs entry is not a non-empty string: {rel!r}"
        p = contained_path(scratch / rel, [scratch])
        if p is None:
            return [], f"output escapes scratch_dir: {rel!r}"
        if not p.is_file():
            return [], f"missing scratch output: {rel!r}"
        resolved.append(p)
    if not resolved:
        return [], "outputs is empty"
    return resolved, None


def _identical_segment_reports(sources: list[Path], scratch: Path, segment_dirs: list[str]) -> Optional[str]:
    """A refusal when two segment reports (`synthesis.md` at the root or in a segment dir) hold identical bytes."""
    reports = [
        p for p in sources
        if p.name == "synthesis.md"
        and p.parent in (scratch, *(scratch / d for d in segment_dirs))
    ]
    seen: dict[bytes, Path] = {}
    for p in reports:
        data = p.read_bytes()
        first = seen.setdefault(data, p)
        if first is not p:
            names = " and ".join(q.relative_to(scratch).as_posix() for q in (first, p))
            return (f"two segment reports hold identical bytes ({names}): one segment overwrote the "
                    "other; give each segment its own report and re-run research.close")
    return None


def _secret_hits(sources: list[Path], scratch: Path) -> list[str]:
    hits: list[str] = []
    for src in sources:
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pattern in _SECRET_PATTERNS:
                if pattern.search(line):
                    hits.append(f"{src.relative_to(scratch).as_posix()}:{lineno}: {name}")
                    break
    return hits


def _archived_bytes(src: Path, roots: list[tuple[str, str]]) -> bytes:
    """Bytes to archive for `src`: UTF-8 text gets machine-absolute roots rewritten, anything else
    (and every local-only run, which has no roots) is copied byte-for-byte."""
    data = src.read_bytes()
    if not roots:
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    return relativize_text(text, roots).encode("utf-8")


_MD_INLINE_LINK_RE = re.compile(
    r"\]\(\s*(?P<target><[^>\n]*>|[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?P<title>\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_MD_REF_DEF_RE = re.compile(r"^(?P<head>\s{0,3}\[[^\]\n]+\]:[ \t]*)(?P<target><[^>\n]*>|\S+)")
_MD_FENCE_RE = re.compile(r"^\s{0,3}(?:```|~~~)")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")


def _link_path(target: str) -> Optional[tuple[str, str, bool]]:
    """Split a Markdown link target into (path, "#fragment or ?query" suffix, angle-bracketed), or None
    when it is not a relative file link (empty, anchor-only, scheme URL, absolute or network path)."""
    angled = target.startswith("<") and target.endswith(">")
    raw = target[1:-1] if angled else target
    cut = min((i for i in (raw.find("#"), raw.find("?")) if i >= 0), default=len(raw))
    path, suffix = raw[:cut], raw[cut:]
    if not path or _URL_SCHEME_RE.match(path) or path.startswith(("/", "\\")):
        return None
    return path, suffix, angled


def _link_resolved(file_rel: str, path: str) -> str:
    """Posix path of the link `path` as written in `file_rel`, normalised against that file's folder."""
    return posixpath.normpath(posixpath.join(posixpath.dirname(file_rel), unquote(path)))


def _link_text(path: str) -> str:
    return path.replace("%", "%25").replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _map_markdown_links(text: str, mapper) -> str:
    """Apply `mapper(target) -> target` to every inline and reference-definition link target outside
    fenced code blocks."""
    out: list[str] = []
    fenced = False
    for line in text.splitlines(keepends=True):
        if _MD_FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced:
            ref = _MD_REF_DEF_RE.match(line)
            if ref:
                line = line[: ref.start("target")] + mapper(ref.group("target")) + line[ref.end("target"):]
            line = _MD_INLINE_LINK_RE.sub(
                lambda m: m.group(0)[: m.start("target") - m.start()]
                + mapper(m.group("target"))
                + m.group(0)[m.end("target") - m.start():],
                line,
            )
        out.append(line)
    return "".join(out)


def _rewrite_archive_links(
    pairs: list[tuple[Path, Path]], payload: dict[Path, bytes], scratch: Path, dest_dir: Path
) -> list[dict]:
    """Rewrite, in place in `payload`, each relative Markdown link between archived .md files to its
    target's archived location, then return every relative link in the archived .md files that still
    does not resolve (a flag for the caller, never a refusal)."""
    moved = {src.relative_to(scratch).as_posix(): dst.relative_to(dest_dir).as_posix() for src, dst in pairs}
    archived = set(moved.values())
    broken: list[dict] = []
    for src, dst in pairs:
        if dst.suffix.lower() != ".md":
            continue
        try:
            text = payload[dst].decode("utf-8")
        except UnicodeDecodeError:
            continue
        src_rel = src.relative_to(scratch).as_posix()
        dst_rel = dst.relative_to(dest_dir).as_posix()

        def rewrite(target: str) -> str:
            parts = _link_path(target)
            if parts is None:
                return target
            path, suffix, angled = parts
            new_rel = moved.get(_link_resolved(src_rel, path))
            if new_rel is None:
                origin = Path(os.path.normpath(scratch / posixpath.dirname(src_rel) / unquote(path)))
                if origin.is_relative_to(scratch) or not origin.exists():
                    return target
                try:
                    fresh = _link_text(posixpath.relpath(origin.as_posix(), (dest_dir / posixpath.dirname(dst_rel)).as_posix()))
                except ValueError:
                    return target
                return f"<{fresh}{suffix}>" if angled else fresh + suffix
            fresh = _link_text(posixpath.relpath(new_rel, posixpath.dirname(dst_rel) or "."))
            return f"<{fresh}{suffix}>" if angled else fresh + suffix

        text = _map_markdown_links(text, rewrite)

        def check(target: str) -> str:
            parts = _link_path(target)
            if parts is not None:
                resolved = _link_resolved(dst_rel, parts[0])
                if resolved not in archived and not Path(os.path.normpath(dest_dir / resolved)).exists():
                    broken.append({"file": dst_rel, "link": parts[0]})
            return target

        _map_markdown_links(text, check)
        payload[dst] = text.encode("utf-8")
    return broken


def _sizing_audience(sizing_path: Path) -> object:
    """The sizing's ``research.audience`` as written (validated by ``_research_trail.record``), None
    when the file is unreadable, not a mapping, or carries no such key. Must run before the research
    block is dropped."""
    import yaml

    try:
        data = yaml.safe_load(sizing_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    block = data.get("research") if isinstance(data, dict) else None
    return block.get("audience") if isinstance(block, dict) else None


_ASK_TARGET_RE = re.compile(r"^\s*(?:\d+\.\s+)?(?:Target:\s*(?P<target>\S+)|(?P<repo>repo target:))", re.IGNORECASE)


def _block_names_only_web(block: object) -> bool:
    """True when a sizing research block reaches no source but web: sources, targets, seeds, question_targets and primary."""
    if not isinstance(block, dict) or block.get("primary"):
        return False
    sources = block.get("sources") or []
    if not isinstance(sources, list) or any(s != "web" for s in sources):
        return False
    for key in ("targets", rc.QUESTION_TARGETS_KEY):
        entries = block.get(key) or []
        if not isinstance(entries, list) or any(
            not isinstance(e, dict) or e.get("source") != "web" for e in entries
        ):
            return False
    seeds = block.get("seeds") or []
    return isinstance(seeds, list) and all(
        isinstance(s, dict) and rc.SEED_KIND_SOURCE.get(s.get("kind")) == "web" for s in seeds
    )


def _web_only_research(scratch: Path, sizing_path: Optional[Path]) -> bool:
    """True when the run's own records show research that reaches the web alone, never the repo or its corpus.

    A given sizing must carry a research block naming only web; the run's ``ask.md`` must carry a
    ``Target: web`` line, no other ``Target:`` line and no ``repo target:`` line. A run with neither record, an unreadable
    record, or any other source is not web-only: unknown never exempts.
    """
    import yaml

    seen = False
    if sizing_path is not None:
        try:
            data = yaml.safe_load(sizing_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return False
        if not (isinstance(data, dict) and _block_names_only_web(data.get("research"))):
            return False
        seen = True
    ask = scratch / "ask.md"
    if ask.is_file():
        try:
            lines = ask.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return False
        web_line = False
        for line in lines:
            m = _ASK_TARGET_RE.match(line)
            if not m:
                continue
            if m.group("repo") or m.group("target").lower() != rc.DEFAULT_SCOUT_TARGET:
                return False
            web_line = True
        seen = seen or web_line
    return seen


def _sizing_permanence(sizing_path: Path) -> object:
    """The sizing's ``research.permanence`` as written (validated by ``_research_trail.record``),
    None when the file is unreadable, not a mapping, or carries no such key. Must run before the
    research block is dropped."""
    import yaml

    try:
        data = yaml.safe_load(sizing_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    block = data.get("research") if isinstance(data, dict) else None
    return block.get("permanence") if isinstance(block, dict) else None


def _landed_promote_requested(trail_path: Path) -> bool:
    """Whether an already-landed trail carries ``promote_requested: true``. A re-close finds the
    sizing's research block dropped and must keep the flag the first close wrote."""
    import yaml

    try:
        data = yaml.safe_load(trail_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    return isinstance(data, dict) and data.get("promote_requested") is True


def _landed_audience(trail_path: Path) -> object:
    """The ``audience`` an already-landed trail carries, None when absent or unreadable. A re-close
    finds the sizing's research block dropped and must keep the stamp the first close wrote."""
    import yaml

    try:
        data = yaml.safe_load(trail_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data.get("audience") if isinstance(data, dict) else None


def _extends(old_text: str, new_text: str) -> bool:
    """True when `new_text` is `old_text` plus outputs: every key but ``output_count``, ``paths``
    and the deferral flag lines is equal, the old paths are a subset of the new, and the count did not shrink."""
    def split(text: str) -> tuple[list[str], list[str], Optional[int]]:
        head: list[str] = []
        paths: list[str] = []
        count: Optional[int] = None
        for line in text.splitlines():
            if line.startswith("  - "):
                paths.append(line[4:])
            elif line.startswith("output_count: "):
                try:
                    count = int(line[len("output_count: "):])
                except ValueError:
                    return [], [], None
            elif not line.startswith(("paths:", "deferral_flags:", "deferral_flag_count:")):
                head.append(line)
        return head, paths, count

    old_head, old_paths, old_count = split(old_text)
    new_head, new_paths, new_count = split(new_text)
    if old_count is None or new_count is None or not old_head or old_head != new_head:
        return False
    return set(old_paths) <= set(new_paths) and old_count <= new_count


def _strays(worktree: Path, dest_dir: Path, since: float) -> list[str]:
    """Untracked files under docs/research/, outside `dest_dir`, modified at or after `since`."""
    root = worktree / _RESEARCH_DIR
    if not root.is_dir():
        return []
    try:
        tracked = set(parse_index_stat(worktree))
    except (IndexParseError, OSError):
        return []
    found: list[str] = []
    for dirpath, _dirs, files in os.walk(root):
        here = Path(dirpath)
        if here == dest_dir or dest_dir in here.parents:
            continue
        for name in files:
            path = here / name
            rel = path.relative_to(worktree).as_posix()
            try:
                if rel not in tracked and path.stat().st_mtime >= since:
                    found.append(rel)
            except OSError:
                continue
    return sorted(found)


def _landed_sha(worktree: Path, subject: str) -> Optional[str]:
    common = resolve_git_common_dir(worktree)
    head = head_sha(worktree)
    if head is None:
        return None
    for i, (sha, commit) in enumerate(commit_walk.walk(common, head)):
        if i >= _WALK_LIMIT:
            break
        if (commit.get("message") or "").split("\n", 1)[0].strip() == subject:
            return sha
    return None


def _own_strays(worktree: Path, strays: list[str], session_id: Optional[str]) -> list[str]:
    """The `strays` this session holds the sole write claim on (DR-258 ``commit_set``).

    Without a session id nothing is attributable, so nothing is own: the close never reports a
    file as the caller's without a claim showing it. A stray under another run's ``<topic>/<date>-<slug>``
    directory is that run's deliverable, never own (one session runs several research runs).
    """
    if not strays or not session_id:
        return []
    mine = set(claim_index.commit_set(session_id, cwd=str(worktree)).paths)
    return [s for s in strays if s in mine and not _under_a_run_dir(s)]


def _under_a_run_dir(rel: str) -> bool:
    """True when the repo-relative `rel` sits below a conforming ``docs/research/<topic>/<date>-<slug>/``."""
    parts = Path(rel).relative_to(_RESEARCH_DIR).parts
    return len(parts) > 2 and layout.classify("/".join(parts[:2])) == layout.RUN_DIR


def _free_run_dir(worktree: Path, run_id: str, topic: str, date: str, run_slug: str):
    """The run dir this close files under: ``<date>-<slug>``, or the first ``<date>-<slug>-vN`` (N>=2)
    whose trail record is absent or names ``run_id``; a dir whose trail names another run is skipped."""
    for n in range(1, 1000):
        run_rel = layout.run_dir(topic, date, run_slug if n == 1 else f"{run_slug}-v{n}")
        trail = worktree / _research_trail.trail_rel((_RESEARCH_DIR / run_rel).as_posix())
        if not trail.is_file():
            return run_rel
        try:
            with trail.open(encoding="utf-8") as fh:
                head = fh.readline().strip()
        except (OSError, UnicodeDecodeError):
            return run_rel
        if head == f"run_id: {json.dumps(run_id)}":
            return run_rel
    raise ValueError(f"no free versioned run dir for {run_slug!r} on {date}")


def _resolve_landed(worktree: Path, ref: str) -> Optional[str]:
    """The full sha of the commit `ref` (hex, 7-40 chars) names when it is HEAD or an ancestor of HEAD, else None."""
    ref = ref.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", ref):
        return None
    head = head_sha(worktree)
    if head is None:
        return None
    for i, (sha, _commit) in enumerate(commit_walk.walk(resolve_git_common_dir(worktree), head)):
        if i >= _MET_BY_WALK_LIMIT:
            break
        if sha.startswith(ref):
            return sha
    return None


def _settle_met_by(worktree: Path, sizing_rel: str, met_by: dict, run_id: str) -> tuple[list[str], Optional[str]]:
    """Closes the register rows `met_by` names (`{row id: landed commit}`) against their commit: each row is stamped met,
    wired with the ancestry fact as evidence, and `<run_id>@<sha>` in its own `met_by`. Returns `(settled ids, refusal)`;
    a refusal (unknown row, commit not at or behind HEAD) writes nothing. A row already settled is left as is."""
    full: dict[str, str] = {}
    for row_id, ref in met_by.items():
        sha = _resolve_landed(worktree, ref)
        if sha is None:
            return [], f"met_by {row_id}: {ref!r} is not a commit at or behind HEAD"
        full[row_id] = sha
    stamps = {
        row_id: (
            f"{run_id}@{sha}",
            f"git merge-base --is-ancestor {sha} HEAD",
            f"{sha} is HEAD or an ancestor of HEAD",
        )
        for row_id, sha in full.items()
    }
    return _stamp_met(worktree, sizing_rel, stamps)


def _settle_answered(worktree: Path, sizing_rel: str, row_ids: list[str], run_id: str, trail_rel: str) -> Optional[str]:
    """Stamps the rows this research answers met, citing the run and the trail record its close commit carries.
    Returns a refusal, else None. `met_by` holds the bare run id: the close commit has no sha yet."""
    evidence = (run_id, f"git cat-file -e HEAD:{trail_rel}", f"{trail_rel} is the trail record of run {run_id}")
    return _stamp_met(worktree, sizing_rel, {row_id: evidence for row_id in row_ids})[1]


def _stamp_met(worktree: Path, sizing_rel: str, stamps: dict) -> tuple[list[str], Optional[str]]:
    """Stamps each `{row id: (met_by ref, evidence command, evidence output)}` row met and wired.
    Returns `(settled ids, refusal)`; deferred and waived rows are left as they are."""
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    settled: list[str] = []
    stamp = ledger._now()

    def edit(rows: list[dict]) -> list[dict]:
        settled.clear()
        by_id = {str(r.get(rr.ROW_ID)): r for r in rows}
        missing = [i for i in stamps if i not in by_id]
        if missing:
            raise MutateAbort(f"register lacks rows to stamp met: {', '.join(missing)}")
        for row_id, (ref, command, output) in stamps.items():
            row = by_id[row_id]
            if row.get(rr.ROW_STATUS) in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED):
                continue
            held = [m for m in row.get(rr.ROW_MET_BY) or [] if isinstance(m, str)]
            row[rr.ROW_STATUS] = rr.STATUS_MET
            row[rr.ROW_WIRED] = True
            row[rr.ROW_WIRED_EVIDENCE] = {
                rr.EVIDENCE_COMMAND: command,
                rr.EVIDENCE_OUTPUT: output,
            }
            row[rr.ROW_MET_BY] = held + ([ref] if ref not in held else [])
            row[rr.ROW_LAST_PROGRESS_AT] = stamp
            settled.append(row_id)
        return rows

    try:
        ledger._mutate_register(worktree, sizing_rel, edit)
    except (ledger.LedgerRefused, OSError) as exc:
        return [], f"met_by not recorded: {exc}"
    return settled, None


def _close_committed(
    worktree: Path,
    scratch: Path,
    run_id: str,
    topic_slug: str,
    outputs: Optional[list],
    segment_dirs: list[str],
    meta: dict,
    local_root_raw: Optional[str] = None,
    halted_segments: Optional[list] = None,
) -> dict:
    """Archive the outputs and commit the trail record: the one commit site of this op.

    A repo run commits the copies and the record in one ``commit_paths`` call; a local-only
    run archives under its ``local_root`` and commits only the record. ``halted_segments``
    is echoed in the reply when given.
    """
    from coordinator_core.locked_write import LockTimeout, held_lock

    args = (worktree, scratch, run_id, topic_slug, outputs, segment_dirs, meta, local_root_raw,
            frozenset(halted_segments or ()))
    sizing_rel = meta.get("sizing_rel")
    try:
        split = _reserved_split(worktree, sizing_rel)
        if split is None:
            if sizing_rel is not None:
                _check_direct_split_sizing(worktree, run_id, sizing_rel)
            result = _close_archived(*args)
        else:
            with held_lock(worktree / sizing_rel, anchor_root=worktree, timeout=0):
                locked_split = _reserved_split(worktree, sizing_rel)
                if locked_split != split:
                    raise ResearchEvidenceRefused("stale_revision")
                result = _close_archived(*args, split=split)
    except LockTimeout:
        result = _evidence_refusal("credit_busy")
    except ResearchEvidenceRefused as exc:
        result = _evidence_refusal(str(exc), detail=exc.detail)
    except Exception as exc:
        if "landed_sha" not in meta:
            raise
        landed = meta["landed_sha"]
        result = _err(
            f"research.close committed {landed or 'a commit'} and then failed: {type(exc).__name__}: {exc}",
            committed=True, sha=landed, deliverable=False,
        )
    if halted_segments is not None:
        result["halted_segments"] = halted_segments
    return result


INCONCLUSIVE_FILE = "inconclusive.md"
_DEFERRAL_KINDS = ("deferred", "unnamed")
_REPORT_NAMES = ("synthesis.md", "digest.md", "verdict.md", INCONCLUSIVE_FILE)


def _acted_on(sources: list[Path], scratch: Path, requested: Optional[list]) -> list[Path]:
    """The outputs a reader acts on: each report (root or segment), each split digest, and every path the caller
    named in `outputs`. Inventories, scope notes and assessments are working files and carry no decision."""
    named = {(scratch / r).resolve() for r in requested or () if isinstance(r, str)}
    return [
        p for p in sources
        if p.name in _REPORT_NAMES or (p.name.startswith("digest-") and p.suffix == ".md") or p.resolve() in named
    ]


def _rulings_refusal(worktree: Path, sources: list, scratch: Path, sizing_rel: Optional[str]) -> tuple[list, list]:
    """One `rulings.gate` pass per markdown output; returns ``(refused, flags)``.

    ``refused`` holds ``{file, defects, locations, message}`` for each output whose reply has a
    non-empty ``contradicted`` or ``citation_defects`` (a relaxed or contradicted PM ruling, a
    missing PM turn or lesson). ``flags`` holds ``{file, line, phrase, text}`` for every deferral
    location (kind ``deferred`` or ``unnamed``) of any output, refused or passing; a deferral alone
    never refuses. The sizing's PM verbatims bind when it is named. A gate that cannot run
    refuses and flags nothing."""
    try:
        from coordinator_core.ops.rulings.gate import gate_text
    except ImportError:
        return [], []
    out: list = []
    flags: list = []
    for src in sources:
        if src.suffix.lower() != ".md":
            continue
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
            reply = gate_text(text, worktree, sizing=sizing_rel)
        except Exception:  # noqa: BLE001 - an unreadable register never blocks a close on its own account
            import logging

            logging.getLogger(__name__).warning("PM-ruling gate could not run: fail-open", exc_info=True)
            continue
        if reply.get("verdict") != "refuse":
            continue
        try:
            name = src.relative_to(scratch).as_posix()
        except ValueError:
            name = src.name
        locations = reply.get("locations") or []
        for loc in locations:
            if loc.get("kind") in _DEFERRAL_KINDS:
                flag = {
                    "file": name, "line": loc.get("line"),
                    "phrase": loc.get("phrase", ""), "text": loc.get("text", ""),
                }
                if flag not in flags:
                    flags.append(flag)
        if reply.get("contradicted") or reply.get("citation_defects"):
            out.append({
                "file": name,
                "defects": reply.get("citation_defects") or [],
                "locations": locations,
                "message": reply.get("message"),
            })
    return out, flags


_GAP_HEADING_RE = re.compile(r"^#{1,6}\s+(?!.*\b(?:no|zero|without|closed|resolved|none)\b).*\bgaps?\b", re.IGNORECASE)
_HEADING_RE = re.compile(r"^#{1,6}\s")
_DECISION_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?decision_required\s*[:=]\s*(?P<item>\S.*)$", re.IGNORECASE)
_PM_NAMED_RE = re.compile(r"\bPM\b|\bproduct manager\b", re.IGNORECASE)
_NOTES_CAP = 50


def _synthesis_notes(sources: list[Path]) -> tuple[list[str], list[str]]:
    """``(gaps, pm_decisions)`` read from the markdown outputs about to be kept.

    ``gaps`` are the lines under a heading naming a gap (coverage, specialist or other); they are recorded on
    the reply and never deferred. ``pm_decisions`` are ``decision_required:`` lines whose text names the PM; a
    ``decision_required`` line that names no PM is a gap. Unreadable files contribute nothing.
    """
    gaps: list[str] = []
    pm_decisions: list[str] = []
    for src in sources:
        if src.suffix.lower() != ".md":
            continue
        try:
            lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        in_gap = False
        for line in lines:
            decision = _DECISION_LINE_RE.match(line)
            if decision:
                item = decision.group("item").strip()
                (pm_decisions if _PM_NAMED_RE.search(item) else gaps).append(item)
                continue
            if _HEADING_RE.match(line):
                in_gap = bool(_GAP_HEADING_RE.match(line))
                continue
            text = line.strip()
            if in_gap and text:
                gaps.append(text.lstrip("-* ").strip())
    return gaps[:_NOTES_CAP], pm_decisions[:_NOTES_CAP]


def _close_archived(
    worktree: Path,
    scratch: Path,
    run_id: str,
    topic_slug: str,
    outputs: Optional[list],
    segment_dirs: list[str],
    meta: dict,
    local_root_raw: Optional[str],
    halted: frozenset,
    *,
    split=None,
) -> dict:
    local = bool(local_root_raw)
    if local:
        from coordinator_core.ops import _research_local

        try:
            archive_root = _research_local.outside_checkouts(Path(local_root_raw), "local_root")
        except _research_local.LocalRootError as exc:
            return _err(str(exc))
    else:
        archive_root = worktree / _RESEARCH_DIR
    if split is not None and not local and meta["tier"] == "scouts":
        outputs = [*outputs, *(p.name for p in sorted(scratch.glob("digest-*.md")) if p.is_file())]
        _answer_from_scout_digests(
            worktree, scratch, split[1].slice_sizing, meta["value_class"],
        )
    sources, problem = _resolve_outputs(scratch, outputs, segment_dirs, halted)
    if problem:
        return _err(problem)
    problem = _identical_segment_reports(sources, scratch, segment_dirs)
    if problem:
        return _err(problem, deliverable=False)
    hits = _secret_hits(sources, scratch)
    if hits:
        return _err(
            "secret-shaped values in the run's outputs; redact them in scratch (record key names "
            "only) and re-run research.close",
            secret_hits=hits,
        )
    # Requirement: a closed report never relaxes, contradicts or mis-cites a standing PM ruling.
    refused, deferral_flags = _rulings_refusal(
        worktree, _acted_on(sources, scratch, outputs), scratch, meta.get("sizing_rel")
    )
    if refused:
        return _err(
            "research output relaxes, contradicts or mis-cites a standing PM verbatim or ruling; "
            "fulfil it or halt with protest_pm_verbatim, then re-run research.close",
            deliverable=False, rulings_refused=refused,
            **({"deferral_flags": deferral_flags} if deferral_flags else {}),
        )
    since = min(p.stat().st_mtime for p in sources)

    run_slug = re.sub(r"[^a-z0-9]+", "-", topic_slug.lower()).strip("-")
    try:
        run_rel = _free_run_dir(
            worktree, run_id, layout.topic_for(run_slug, meta.get("topic")),
            datetime.date.today().isoformat(), run_slug,
        )
    except ValueError as exc:
        return _err(f"run dir refused: {exc}")
    repo_run_dir = _RESEARCH_DIR / run_rel
    run_dir_rel = repo_run_dir.as_posix()
    dest_dir = archive_root / run_rel
    if not local:
        try:
            _research_roots.resolve(worktree)
        except _research_roots.ResearchRootsError as exc:
            return _err(f"research roots refused: {exc}", key=exc.key)
    if contained_path(dest_dir, [archive_root]) is None:
        return _err(f"destination escapes {str(archive_root)!r}: {str(dest_dir)!r}")
    own_strays: list[str] = []
    peer_files: list[str] = []
    if not local:
        strays = _strays(worktree, dest_dir, since)
        own_strays = _own_strays(worktree, strays, meta.get("session_id"))
        peer_files = [s for s in strays if s not in own_strays]

    kept: dict = {}
    for src in sources:
        dst = dest_dir / layout.child_for(src.relative_to(scratch).as_posix())
        first = kept.setdefault(dst, src)
        if first is not src and first.read_bytes() != src.read_bytes():
            names = " and ".join(p.relative_to(scratch).as_posix() for p in (first, src))
            return _err(f"two different outputs land at the same run-dir child ({names}); rename one")
    pairs = [(src, dst) for dst, src in kept.items()]
    sources = [src for src, _dst in pairs]
    roots = [] if local else [
        (str(scratch), dest_dir.relative_to(worktree).as_posix()),
        (str(worktree), ""),
    ]
    payload = {dst: _archived_bytes(src, roots) for src, dst in pairs}
    broken_links = _rewrite_archive_links(pairs, payload, scratch, dest_dir)
    rel_paths = [] if local else [dst.relative_to(worktree).as_posix() for _, dst in pairs]
    if split is not None and not local:
        required = sorted({layout.child_for(rel) for rel in meta["required_outputs"]})
        archived = {dst.relative_to(dest_dir).as_posix(): data for dst, data in payload.items()}
        if not all(archived.values()) or not set(required) <= archived.keys():
            raise ResearchEvidenceRefused("missing_output")
        research = _research_contract(
            _yaml_mapping((worktree / split[1].slice_sizing).read_bytes()), meta["value_class"],
        )
        _verify_answer_bytes(archived.get(_answer_name(research)), research, archived)
    try:
        trail_rel = _research_trail.trail_rel(run_dir_rel)
        if meta.get("audience") is None and (worktree / trail_rel).is_file():
            meta = {**meta, "audience": _landed_audience(worktree / trail_rel)}
        landed_promote = (worktree / trail_rel).is_file() and _landed_promote_requested(worktree / trail_rel)
        trail_text = _research_trail.render(
            _research_trail.record(
                run_id=run_id,
                sizing=meta["sizing"],
                value_class=meta["value_class"],
                tier=meta["tier"],
                destination="local-only" if local else "repo",
                paths=rel_paths,
                output_count=len(sources),
                audience=meta.get("audience"),
                permanence=meta.get("permanence") or "working",
                promote_requested=landed_promote,
                deferral_flags=deferral_flags,
            )
        )
        if split is not None and not local:
            trail_text += f"required_outputs: {json.dumps(required)}\n"
    except ValueError as exc:
        return _err(f"trail record refused: {exc}")
    promote_run = meta.get("permanence") == "permanent" or landed_promote
    if promote_run:
        if local:
            return _err("a permanent research run cannot be local-only: its outputs are not in the repo")
        promote_audience = meta.get("audience")
        if promote_audience is None:
            return _err(
                "a permanent research run needs an audience (client or internal) on the sizing's "
                "research block to pick its permanent root"
            )
        try:
            _research_roots.resolve(worktree).permanent_for(promote_audience)
        except _research_roots.ResearchRootsError as exc:
            return _err(f"research roots refused: {exc}", key=exc.key)
    trail_path = worktree / trail_rel
    trail_bytes = trail_text.encode("utf-8")
    prior_credit = None
    if split is not None:
        from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract, run_close

        credit_path = (worktree / contract.status_rel(split[1].run_id)).with_name("research-credit.json")
        if credit_path.exists():
            prior_credit = run_close._read_json(credit_path)
            if prior_credit is None:
                raise ResearchEvidenceRefused("state_unreadable")
            if prior_credit.get("trail") != trail_rel or prior_credit.get("producer") != run_id:
                raise ResearchEvidenceRefused("conflicting_credit")
    extend = False
    elsewhere = None if trail_path.is_file() else _research_trail.locate_trail(worktree, run_id)
    if elsewhere is not None:
        return _err(
            f"trail record exists with different content: run {run_id} is already closed at "
            f"{elsewhere}, refusing to overwrite: {trail_rel}",
            dest=elsewhere,
        )
    if trail_path.exists() and (not trail_path.is_file() or trail_path.read_bytes() != trail_bytes):
        if prior_credit is not None:
            raise ResearchEvidenceRefused("conflicting_credit")
        extend = trail_path.is_file() and _extends(
            trail_path.read_text(encoding="utf-8", errors="replace"), trail_text
        )
        if not extend:
            return _err(
                f"trail record exists with different content, refusing to overwrite: {trail_rel}",
                dest=trail_rel,
            )
    for src, dst in pairs:
        if dst.exists() and (not dst.is_file() or dst.read_bytes() != payload[dst]):
            if prior_credit is not None:
                raise ResearchEvidenceRefused("conflicting_credit")
            return _err(
                f"destination exists with different content, refusing to overwrite: {str(dst)!r}",
                dest=str(dest_dir),
            )
    subject = f"research({topic_slug}): close {run_id}"

    pre_drop: Optional[bytes] = None
    pre_route: Optional[bytes] = None
    group_runs = meta.get("group_runs")
    block_note: Optional[str] = None
    open_rows: list = []
    met_settled = False
    if split is None and meta.get("sizing_rel") and not group_runs:
        from coordinator_core.ops.dispatch_emit.research_build_split import research_answered_row_ids
        from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, load_sizing_effective
        from coordinator_core.ops.requirement_register import open_register_rows

        if meta.get("met_by"):
            settled, refusal = _settle_met_by(worktree, meta["sizing_rel"], meta["met_by"], run_id)
            if refusal:
                return _err(refusal)
            met_settled = bool(settled)
        answered: frozenset = frozenset()
        try:
            open_rows = open_register_rows(worktree, meta["sizing_rel"])
            if open_rows and meta.get("spike_verdict") is None:
                # Read before the drop below, which removes the questions and mapping.
                answered = research_answered_row_ids(load_sizing_effective(worktree, meta["sizing_rel"]))
        except SizingFireRefused as exc:
            return _err(f"sizing register not read: {exc}")
        if meta.get("spike_verdict") != INCONCLUSIVE:
            try:
                pre_drop = drop_research_block(worktree, meta["sizing_rel"])
            except ResearchSizingRefused as exc:
                return _err(f"sizing research block not dropped: {exc}")
        owned = [r["id"] for r in open_rows if r["id"] in answered]
        if owned:
            refusal = _settle_answered(worktree, meta["sizing_rel"], owned, run_id, trail_rel)
            if refusal:
                if pre_drop is not None:
                    (worktree / meta["sizing_rel"]).write_bytes(pre_drop)
                return _err(refusal)
            open_rows = open_register_rows(worktree, meta["sizing_rel"])

    # Trap: a retry after the extended trail was written but the commit refused finds equal bytes
    # and resolves the earlier close commit (same subject), leaving the extension uncommitted.
    # A drop that just changed the sizing is uncommitted work, so the run is not landed.
    landed = (
        pre_drop is None and not met_settled
        and trail_path.is_file() and not extend and all(dst.is_file() for _, dst in pairs)
    )
    sha = _landed_sha(worktree, subject) if landed else None
    if prior_credit is not None and (sha is None or sha != prior_credit.get("sha")):
        raise ResearchEvidenceRefused("conflicting_credit")
    if sha is None:
        try:
            for src, dst in pairs:
                if not dst.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(payload[dst])
            trail_path.parent.mkdir(parents=True, exist_ok=True)
            if extend or not trail_path.is_file():
                trail_path.write_bytes(trail_bytes)
        except OSError as exc:
            if pre_drop is not None:
                (worktree / meta["sizing_rel"]).write_bytes(pre_drop)
            return _err(f"cannot write the close outputs: {exc}")
        if split is None and meta.get("sizing_rel") and group_runs and meta.get("spike_verdict") != INCONCLUSIVE:
            siblings = [g for g in group_runs if g != run_id]
            closed = 1 + sum(1 for g in siblings if _research_trail.locate_trail(worktree, g) is not None)
            if closed == len(group_runs):
                try:
                    pre_drop = drop_research_block(worktree, meta["sizing_rel"])
                except ResearchSizingRefused as exc:
                    return _err(f"sizing research block not dropped: {exc}")
            else:
                block_note = f"kept ({closed} of {len(group_runs)} groups closed)"
        if meta.get("spike_verdict") == "not-viable" and split is None and meta.get("sizing_rel"):
            try:
                routed = _route_sizing_to_shape(worktree, meta["sizing_rel"])
            except Exception as exc:
                if pre_drop is not None:
                    (worktree / meta["sizing_rel"]).write_bytes(pre_drop)
                return _err(f"sizing route not set to shape: {exc}")
            if pre_drop is None:
                pre_route = routed
        commit_rel = [*rel_paths, trail_rel]
        if meta.get("sizing_rel") and meta["sizing_rel"] not in commit_rel:
            commit_rel.append(meta["sizing_rel"])
        message = apply_missing_trailers(subject + "\n", worktree, commit_rel)
        try:
            outcome = commit_paths(
                worktree,
                commit_rel,
                message,
                blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=worktree),
            )
            sha = outcome.sha
        except IndexStaleAfterCommit as exc:
            sha = getattr(getattr(exc, "outcome", None), "sha", None)
        except NothingToCommit:
            sha = head_sha(worktree)
        except (CommitRefused, FilterUnsupported, IndexWriteError) as exc:
            restore = pre_drop if pre_drop is not None else pre_route
            if restore is not None:
                (worktree / meta["sizing_rel"]).write_bytes(restore)
            return _err(f"commit refused: {exc}", paths=commit_rel)
    meta["landed_sha"] = sha or ""
    dropped = pre_drop is not None
    note = {"research_block": block_note} if block_note is not None else {}
    spike_verdict = meta.get("spike_verdict")
    if split is None and spike_verdict not in ("not-viable", INCONCLUSIVE) and (
        not open_rows and (dropped or (meta.get("sizing_rel") and not group_runs))
    ):
        released_runs = _release_build_sibling(worktree, run_id, trail_rel, meta.get("sizing_rel"))
        if released_runs is not None:
            note["released_runs"] = [r.run_id for r in released_runs]
            note["released_fires"] = _released_fires(released_runs)
    shared = {
        **note,
        "exit_code": 0,
        "committed": True,
        "research_block_dropped": dropped,
        "sha": sha or "",
        "trail": trail_rel,
        "run_dir": run_dir_rel,
        "workdir": f"{run_dir_rel}/workdir",
        "deliverable": True,
    }
    if own_strays:
        shared["strays"] = own_strays
    if peer_files:
        shared["peer_files"] = peer_files
    if deferral_flags:
        shared["deferral_flags"] = deferral_flags
    if broken_links:
        shared["broken_links"] = broken_links
    if spike_verdict == INCONCLUSIVE:
        shared["inconclusive"] = {"reason": meta.get("inconclusive_reason"), "question_open": True}
        shared["research_block"] = "kept (spike inconclusive; the question stays open)"
    elif spike_verdict:
        shared["exit_route"] = {"verdict": spike_verdict, "next": _SPIKE_NEXT[spike_verdict]}
    if split is not None:
        try:
            shared.update(_credit_research(
                worktree, split, sha, trail_rel, producer=run_id, allow_inherited=False,
            ))
        except ResearchEvidenceRefused as exc:
            shared.update(_evidence_refusal(str(exc), committed=True, detail=exc.detail))
            shared["halted"] = "criterion_not_met"
        except OSError:
            shared.update(_evidence_refusal("state_unreadable", committed=True))
            shared["halted"] = "criterion_not_met"
    if open_rows:
        from coordinator_core.ops.dispatch_emit.ask_compose import HALT_CRITERION_NOT_MET
        from coordinator_core.warp_fire import fire_command

        shared.update(
            exit_code=1,
            deliverable=False,
            halted=HALT_CRITERION_NOT_MET,
            fact=_open_rows_fact(open_rows),
            next="the fire starts the build, not research; or re-run research.close with met_by naming the landed commit per open row",
            open_rows=open_rows,
            next_action={"op": "engine-ask refire", "fire": fire_command(meta["sizing_rel"])},
            close_with={"op": "research.close", "params": {"met_by": {r["id"]: "<landed commit sha>" for r in open_rows}}},
        )
    gaps, pm_decisions = _synthesis_notes(sources)
    if gaps:
        shared["gaps"] = gaps
    if pm_decisions:
        shared.update(exit_code=1, deliverable=False, pm_decisions=pm_decisions)
        shared.setdefault("halted", "pm_decision_required")
        shared.setdefault("fact", f"research landed; {len(pm_decisions)} decision(s) need the PM (pm_decisions in the record)")
    if promote_run and shared.get("exit_code") == 0:
        from coordinator_core.ops import research_promote_out

        promoted = research_promote_out.promote_landed(
            worktree, run_id, "research.close", meta.get("session_id") or ""
        )
        if promoted.get("exit_code") != 0:
            return {
                **shared,
                "exit_code": 1,
                "ok": False,
                "committed": True,
                "deliverable": False,
                "error": f"research.close landed the run but promotion failed: {promoted.get('error')}",
                "committed_close": sha or "",
                "promote_error": promoted.get("error"),
            }
        shared["promoted"] = {
            "sha": promoted.get("sha"),
            "target": promoted.get("target"),
            "source_sha": promoted.get("source_sha"),
        }
    if local:
        return {
            **shared,
            "local_only": True,
            "destination": dest_dir.as_posix(),
            "paths": [dst.as_posix() for _, dst in pairs],
            "claims_out": (dest_dir / topic_slug).as_posix(),
            "run_id": run_id,
        }
    return {**shared, "paths": rel_paths}


class ResearchEvidenceRefused(ValueError):
    """Typed failure to verify or apply a reserved research child's evidence.

    ``str(exc)`` is the ``evidence_reason`` code; ``detail``, when given, is added to the reply's error only.
    """

    def __init__(self, reason: str, detail: Optional[str] = None) -> None:
        super().__init__(reason)
        self.detail = detail


_LINK_REFERENCE = re.compile(
    r"""^(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*"""
    r"""\[(?:\\.|[^\[\]\\\n]|\n(?![ \t]*\n))+\]:[ \t]*(?:\n[ \t]*)?"""
    r"""(?:<[^<>\n]*>|[^<>\s]+)"""
    r"""(?:(?:[ \t]+|[ \t]*\n[ \t]*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?[ \t]*$""",
    re.MULTILINE,
)

class _AnswerText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.opaque = []
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if tag in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
            return
        attributes = dict(attrs)
        if (self.opaque or tag in ("head", "script", "style", "template", "noscript")
                or "hidden" in attributes or attributes.get("aria-hidden") == "true"):
            self.opaque.append(tag)

    def handle_endtag(self, tag):
        if self.opaque and self.opaque[-1] == tag:
            self.opaque.pop()

    def handle_data(self, data):
        if not self.opaque and any(char.isalnum() for char in data):
            self.has_text = True


def _answer_has_text(parser, lines: list[str]) -> bool:
    for token in parser.parse("\n".join(lines)):
        if token.type == "inline":
            text = _AnswerText()
            text.feed(parser.renderer.renderInline(token.children or [], parser.options, {}))
            text.close()
            if text.has_text:
                return True
    return False


def _answer_lines(parser, body: str) -> Iterable[Optional[str]]:
    lines = body.split("\n")
    cursor = 0
    visibility = _AnswerText()
    for token in parser.parse(body):
        if token.type != "html_block":
            continue
        start, end = token.map
        starts_with_comment = token.content.lstrip().startswith("<!--")
        if not visibility.opaque:
            yield from lines[cursor:start]
            if starts_with_comment:
                yield from lines[start:end]
        visibility.has_text = False
        visibility.feed(token.content)
        if not starts_with_comment:
            yield None if visibility.has_text else ""
        cursor = end
    if not visibility.opaque:
        yield from lines[cursor:]


def _evidence_refusal(reason: str, *, committed: bool = False, detail: Optional[str] = None) -> dict:
    error = f"research evidence: {reason}" + (f": {detail}" if detail else "")
    return _err(error, evidence_reason=reason, deliverable=False, committed=committed)


def _yaml_mapping(data) -> dict:
    import yaml

    try:
        parsed = yaml.safe_load(data) if data else None
    except (UnicodeDecodeError, yaml.YAMLError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _reserved_split(worktree: Path, sizing_rel: Optional[str]):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract, run_close

    if not sizing_rel:
        return None
    try:
        sizing = _yaml_mapping((worktree / sizing_rel).read_bytes())
    except OSError as exc:
        raise ResearchEvidenceRefused("state_unreadable") from exc
    analysis = sizing.get("em_analysis")
    marker = contract.parse_ask_parent(analysis.get("ask_parent")) if isinstance(analysis, dict) else None
    if marker is None:
        return None
    parent_id, run_id = marker
    parent = run_close._load_parent(worktree, parent_id, contract)
    if parent is None or parent.parent_id != parent_id:
        raise ResearchEvidenceRefused("wrong_family")
    children = [r for r in parent.runs if r.run_id == run_id or r.slice_sizing == sizing_rel]
    if len(children) != 1:
        raise ResearchEvidenceRefused("ambiguous_producer" if children else "wrong_family")
    child = children[0]
    if child.run_id != run_id or child.slice_sizing != sizing_rel:
        raise ResearchEvidenceRefused("wrong_family")
    builds = [r for r in parent.runs if r.label == "build" and run_id in r.after]
    if child.label != "research" or not builds:
        return None
    if len(builds) != 1 or not all(safe_id(r.run_id) for r in parent.runs):
        raise ResearchEvidenceRefused("wrong_family")
    return parent, child, builds[0]


def _check_direct_split_sizing(worktree: Path, run_id: str, sizing_rel: str) -> None:
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract, run_close

    status = run_close._read_json(worktree / contract.status_rel(run_id)) or {}
    parent_id = status.get("parent_id") or run_close._own_parent_id(worktree, run_id, contract)
    parent = run_close._load_parent(worktree, parent_id, contract) if parent_id else None
    if parent is not None and any(
        run.run_id == run_id and run.label == "research" and run.slice_sizing != sizing_rel
        for run in parent.runs
    ):
        raise ResearchEvidenceRefused("wrong_family")


def _uncited(citation: str, cited_paths: set[str]) -> list[str]:
    """The paths on one ``Evidence:`` value that are not archived outputs; empty when the value is sound.

    Paths are separated by ``;`` or ``,``. The whole value, then each ``;`` part, is tried as one path
    first, so a name containing a separator still resolves.
    """
    def known(path: str) -> bool:
        return path in cited_paths or layout.child_for(path) in cited_paths

    if known(citation):
        return []
    parts = [p.strip() for p in citation.split(";") if p.strip()] or [""]
    return [
        path for part in parts if not known(part) for path in (p.strip() for p in part.split(",")) if not known(path)
    ]


def _verify_answer(body: str, headings: tuple[str, ...], cited_paths: set[str]) -> None:
    from markdown_it import MarkdownIt

    parser = MarkdownIt("commonmark")
    by_heading: dict[str, list[str]] = {}
    section = None
    fence_end = None
    in_comment = False
    comment = re.compile(r"<!--.*?(-->|$)")
    indented = re.compile(r"^(?: {4}| {0,3}\t)")
    block_answers = set()
    for line in _answer_lines(parser, body):
        if line is None:
            if section is not None:
                block_answers.add(section)
            continue
        if fence_end is not None:
            if fence_end.fullmatch(line):
                fence_end = None
            continue
        if in_comment:
            end = line.find("-->")
            if end >= 0:
                suffix = line[end + 3:]
                in_comment = any(not hidden[1] for hidden in comment.finditer(suffix))
                prose = comment.sub("", suffix).strip()
                if section is not None and prose and not prose.startswith(("#", ">", "Evidence:")):
                    by_heading[section].append(prose)
            continue
        fence = re.match(r"^ {0,3}(`{3,})(?!`)[^`]*$|^ {0,3}(~{3,}).*$", line)
        if fence:
            marker = fence.group(1) or fence.group(2)
            fence_end = re.compile(rf" {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*")
            continue
        if indented.match(line):
            if section is not None:
                by_heading[section].append(line)
            continue
        visible = []
        start = 0
        for hidden in comment.finditer(line):
            visible.append(line[start:hidden.start()])
            start = hidden.end()
            in_comment = not hidden[1]
        if start:
            # A line beginning with a comment cannot introduce answer markup after its closer.
            if not visible[0].strip():
                continue
            line = " ".join([*visible, line[start:]])
        heading = re.fullmatch(r" {0,3}(#{1,2})(?:[ \t]+(.*))?", line)
        if heading:
            title = " ".join((heading[2] or "").split())
            section = title if heading[1] == "##" and title in headings else None
            if section is not None:
                if section in by_heading:
                    raise ResearchEvidenceRefused("invalid_answer")
                by_heading[section] = []
        elif section is not None:
            by_heading[section].append(line.strip())
    for heading in headings:
        if heading not in by_heading:
            raise ResearchEvidenceRefused("missing_answer")
        visible = _LINK_REFERENCE.sub("", "\n".join(by_heading[heading]))
        lines = [line for line in visible.splitlines() if not indented.match(line)]
        evidence_lines = [line for line in lines if line.startswith("Evidence:")]
        answer = [line if not line.startswith(("#", ">", "Evidence:")) else "" for line in lines]
        if heading not in block_answers and not _answer_has_text(parser, answer):
            raise ResearchEvidenceRefused("missing_output")
        if not evidence_lines:
            raise ResearchEvidenceRefused("missing_citation", f"section `## {heading}` has no `Evidence:` line")
        for line in evidence_lines:
            bad = _uncited(line.removeprefix("Evidence:").strip(), cited_paths)
            if bad:
                named = ", ".join(repr(path) if path else "an empty entry" for path in bad)
                raise ResearchEvidenceRefused(
                    "missing_citation",
                    f"section `## {heading}`, line `{line}`: not an archived output of this run: {named}",
                )


def _research_contract(sizing: dict, value_class: Optional[str]) -> dict:
    research = sizing.get("research")
    if "research" not in sizing or research is None:
        return _dropped_research_contract(sizing)
    if not isinstance(research, dict) or (research.get("value_class")
                                         and research["value_class"] != value_class):
        raise ResearchEvidenceRefused("stale_revision")
    return research


def _dropped_research_contract(sizing: dict) -> dict:
    """The research contract of a reserved child whose block a build_only revise removed, else stale_revision.

    Rebuilt from the evidence criterion the split wrote outside the block (the `research-evidence`
    register row, else the exit criterion); a criterion that is not exactly the split's refuses.
    """
    from coordinator_core.ops.dispatch_emit.research_build_split import (
        RESEARCH_EVIDENCE_ROW_ID, research_from_criterion,
    )

    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, dict) else None
    texts = [r.get("source_text") for r in rows if isinstance(r, dict) and r.get("id") == RESEARCH_EVIDENCE_ROW_ID] \
        if isinstance(rows, list) else []
    criterion = sizing.get("exit_criterion")
    if isinstance(criterion, dict):
        texts.append(criterion.get("statement"))
    for text in texts:
        research = research_from_criterion(text)
        if research is not None:
            return research
    raise ResearchEvidenceRefused("stale_revision")


def _answer_name(research: dict) -> str:
    return "verdict.md" if research.get("value_class") == rc.SPIKE_CLASS else "synthesis.md"


def _verify_answer_bytes(data: Optional[bytes], research: dict, paths: Iterable[str]) -> None:
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.ops.dispatch_emit.research_build_split import research_answer_headings

    if not data:
        raise ResearchEvidenceRefused("missing_output")
    try:
        text = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ResearchEvidenceRefused("invalid_answer") from exc
    frontmatter = split_frontmatter(text)
    body = frontmatter.body_with_leading_newline if frontmatter else text
    _verify_answer(body, research_answer_headings(research), {p for p in paths if p.startswith("outputs/")})


def _verify_research(worktree: Path, split, sha: str, trail_rel: str, producer: Optional[str]) -> dict:
    from coordinator_core.git.git_objects import read_object, read_object_header
    from coordinator_core.git.rollback_check import _blob_at_commit
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract, run_close

    parent, child, _ = split
    trail = PurePosixPath(trail_rel)
    if (len(trail.parts) != 5 or trail.parts[:2] != ("docs", "research")
            or layout.classify("/".join(trail.parts[2:-1])) != layout.RUN_DIR
            or trail.name != _research_trail.TRAIL_NAME or trail.as_posix() != trail_rel):
        raise ResearchEvidenceRefused("invalid_trail")
    common = resolve_git_common_dir(worktree)
    head = head_sha(worktree, fresh=True)
    commit = next((meta for rev, meta in islice(commit_walk.walk(common, head), _WALK_LIMIT)
                   if rev == sha), None) if head and sha else None
    if commit is None:
        raise ResearchEvidenceRefused("stale_revision")

    def current_oid(path):
        oid = _blob_at_commit(common, sha, path)
        return oid if isinstance(oid, str) and (sha == head or oid == _blob_at_commit(common, head, path)) else None

    def blob(path):
        oid = current_oid(path)
        obj = read_object(common, oid) if oid else None
        return obj[1] if obj and obj[0] == "blob" else None

    record = _yaml_mapping(blob(trail_rel))
    prior = commit["parents"][0] if commit["parents"] else None
    if not record or (prior and _blob_at_commit(common, sha, trail_rel)
                      == _blob_at_commit(common, prior, trail_rel)):
        raise ResearchEvidenceRefused("invalid_trail")
    named = record.get("run_id")
    subject = commit["message"].split("\n", 1)[0]
    if (not isinstance(named, str) or not safe_id(named) or (producer is not None and producer != named)
            or not re.fullmatch(r"research\([^)]*\): close " + re.escape(named), subject)
            or record.get("sizing") != child.slice_sizing):
        raise ResearchEvidenceRefused("wrong_family")
    if named != child.run_id:
        if not named.startswith("pipeline-research-"):
            raise ResearchEvidenceRefused("wrong_family")
        if (any(r.run_id == named for r in parent.runs)
                or (worktree / contract.status_rel(named)).exists()
                or (worktree / contract.run_parent_copy_rel(named)).exists()):
            raise ResearchEvidenceRefused("ambiguous_producer")
    committed_sizing = blob(child.slice_sizing)
    live_sizing = (worktree / child.slice_sizing).read_bytes()
    if committed_sizing is None or committed_sizing.replace(b"\r\n", b"\n") != live_sizing.replace(b"\r\n", b"\n"):
        raise ResearchEvidenceRefused("stale_revision")
    research = _research_contract(_yaml_mapping(committed_sizing), record.get("value_class"))
    paths = record.get("paths")
    if (record.get("destination") != "repo" or not isinstance(paths, list)
            or len(paths) != record.get("output_count")):
        raise ResearchEvidenceRefused("missing_output")
    prefix = trail.parent.as_posix() + "/"
    legacy = producer is None and _LEGACY_EVIDENCE.get(child.run_id) == sha
    required = record.get("required_outputs", [] if legacy else None)
    if not isinstance(required, list) or not all(isinstance(rel, str) and rel for rel in required):
        raise ResearchEvidenceRefused("missing_output_contract")
    listed = set()
    for rel in paths:
        if (not isinstance(rel, str) or not rel.startswith(prefix) or "\\" in rel
                or any(p in ("", ".", "..") for p in rel.split("/")) or rel == trail_rel or rel in listed):
            raise ResearchEvidenceRefused("invalid_trail")
        listed.add(rel)
        oid = current_oid(rel)
        header = read_object_header(common, oid) if oid else None
        if not header or header[0] != "blob" or header[1] == 0:
            raise ResearchEvidenceRefused("missing_output")
    answer = prefix + _answer_name(research)
    if answer not in listed or not all(prefix + rel in listed for rel in required):
        raise ResearchEvidenceRefused("missing_output")
    data = blob(answer)
    if not data:
        raise ResearchEvidenceRefused("missing_output")
    if not legacy:
        _verify_answer_bytes(data, research, (rel.removeprefix(prefix) for rel in listed))
    return {"run_id": child.run_id, "parent_id": parent.parent_id, "sizing": child.slice_sizing,
            "producer": named, "sha": sha, "trail": trail_rel, "answers": [answer]}


def _research_block_dropped(worktree: Path, sizing_rel: str) -> bool:
    """True when the child's sizing has no `research` key: a build_only revise removed the block, so the
    rows the ledger bound to it beside `research-evidence` are the build's to meet, not the research's."""
    return "research" not in _yaml_mapping((worktree / sizing_rel).read_bytes())


def _inherited_rows(worktree: Path, child, build) -> set[str]:
    from coordinator_core.ops.dispatch_emit.research_build_split import RESEARCH_EVIDENCE_ROW_ID

    def rows(sizing):
        if contained_path(worktree / sizing, [worktree / record_homes.home_rel("sizings")]) is None:
            raise ResearchEvidenceRefused("wrong_family")
        doc = _yaml_mapping((worktree / sizing).read_bytes())
        register = doc.get("requirement_register")
        items = register.get("rows") if isinstance(register, dict) else None
        return {r["id"]: r for r in items if isinstance(r, dict) and isinstance(r.get("id"), str)} if isinstance(items, list) else {}

    research_rows = rows(child.slice_sizing)
    if RESEARCH_EVIDENCE_ROW_ID in research_rows:
        return set()
    build_rows = rows(build.slice_sizing)
    return {key for key, row in research_rows.items() if build_rows.get(key) == row}


def _credit_research(worktree: Path, split, sha, trail_rel, *, producer=None, allow_inherited: bool) -> dict:
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract, run_close
    from coordinator_core.ops.dispatch_emit.research_build_split import RESEARCH_EVIDENCE_ROW_ID
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
    from coordinator_core.ops.requirement_register import open_register_rows
    from coordinator_core.session import claimed_write
    from coordinator_core.warp_fire import fire_command

    parent, child, build = split
    status_path = worktree / contract.status_rel(child.run_id)
    status = run_close._read_json(status_path)
    if status is None and status_path.exists():
        raise ResearchEvidenceRefused("state_unreadable")
    status = status or {}
    if status.get("parent_id", parent.parent_id) != parent.parent_id:
        raise ResearchEvidenceRefused("wrong_family")
    if status.get(contract.CLOSED_BY_KEY, trail_rel) != trail_rel:
        raise ResearchEvidenceRefused("conflicting_credit")
    credit = _verify_research(worktree, split, sha, trail_rel, producer)
    try:
        open_rows = open_register_rows(worktree, child.slice_sizing)
    except SizingFireRefused as exc:
        raise ResearchEvidenceRefused("stale_revision") from exc
    covered = {RESEARCH_EVIDENCE_ROW_ID}
    if _research_block_dropped(worktree, child.slice_sizing):
        covered |= {row["id"] for row in open_rows}
    elif allow_inherited and open_rows:
        covered |= _inherited_rows(worktree, child, build)
    remaining = [row for row in open_rows if row["id"] not in covered]
    if remaining:
        return _err("research sizing has open requirements", committed=True, deliverable=False,
                    sha=sha, halted="criterion_not_met", open_rows=remaining,
                    fact=_open_rows_fact(remaining),
                    next_action={"op": "engine-ask refire", "fire": fire_command(child.slice_sizing)})

    credit_path = status_path.with_name("research-credit.json")
    prior = run_close._read_json(credit_path)
    if credit_path.exists() and prior != credit:
        raise ResearchEvidenceRefused("conflicting_credit")
    try:
        if prior is None:
            claimed_write.replace_text(credit_path, json.dumps(credit, sort_keys=True) + "\n")
        if status.get(contract.CLOSED_BY_KEY) is None and status.get("status") != contract.STATUS_LANDED:
            closed = {**status, "status": contract.STATUS_HALTED,
                      "parent_id": parent.parent_id, contract.CLOSED_BY_KEY: trail_rel}
            claimed_write.replace_text(status_path, json.dumps(closed, sort_keys=True) + "\n")
    except OSError as exc:
        raise ResearchEvidenceRefused("release_interrupted") from exc
    _, view = run_close.release_view(worktree, parent, own_run_id=child.run_id)
    released = [build] if fire_command(build.slice_sizing) in view["released"] else []
    return {"exit_code": 0, "committed": True, "deliverable": True, "sha": sha, "trail": trail_rel,
            "research_credit": credit, "released_runs": [r.run_id for r in released],
            "released_fires": _released_fires(released)}


def _recover_research(worktree: Path, params: dict) -> dict:
    from coordinator_core.locked_write import LockTimeout, held_lock

    evidence = params["evidence"]
    sha = evidence.get("sha") if isinstance(evidence, dict) else None
    trail_rel = evidence.get("trail") if isinstance(evidence, dict) else None
    sizing_rel = params.get("sizing")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or not isinstance(trail_rel, str):
        return _evidence_refusal("invalid_trail")
    if (not isinstance(sizing_rel, str) or not sizing_rel.startswith(record_homes.home_rel("sizings") + "/")
            or contained_path(worktree / sizing_rel, [worktree / record_homes.home_rel("sizings")]) is None):
        return _evidence_refusal("wrong_family")
    try:
        with held_lock(worktree / sizing_rel, anchor_root=worktree, timeout=0):
            split = _reserved_split(worktree, sizing_rel)
            if split is None or split[1].run_id != params.get("run_id"):
                return _evidence_refusal("wrong_family")
            return _credit_research(worktree, split, sha, trail_rel, allow_inherited=True)
    except LockTimeout:
        return _evidence_refusal("credit_busy")
    except ResearchEvidenceRefused as exc:
        return _evidence_refusal(str(exc), detail=exc.detail)
    except OSError:
        return _evidence_refusal("state_unreadable")


def _split_ask_run(worktree: Path, sizing_rel: str) -> Optional[tuple[str, str]]:
    """``(parent_id, run_id)`` of the split run whose slice sizing is ``sizing_rel``, None when none matches."""
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close

    warp = worktree / Path(contract.parent_record_rel("x")).parents[1]
    for rec in sorted(warp.glob("*/parent.json")):
        data = run_close._read_json(rec)
        try:
            parent = contract.ParentRecord.from_json(data) if data else None
        except (ValueError, KeyError, TypeError):
            continue
        for run in parent.runs if parent else ():
            if run.slice_sizing == sizing_rel:
                return parent.parent_id, run.run_id
    return None


def _release_build_sibling(
    worktree: Path, run_id: str, trail_rel: str, sizing_rel: Optional[str] = None,
) -> Optional[list]:
    """``SiblingRun`` records freed by closing the research run ``run_id``, or None when no sibling status is found.

    The trail record marks the halted-shaped status ``closed_by`` so its ``after`` successor releases.
    A pipeline-research run has no status under its own id: the split ask run whose parent-record
    slice sizing is ``sizing_rel`` is closed instead, its status file created when the slice never
    bound one.
    """
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close
    from coordinator_core.session import claimed_write
    from coordinator_core.warp_fire import fire_command

    reply = run_close.sibling_release(worktree, run_id, landed_sha=None, closed_by=trail_rel)
    if not reply and sizing_rel:
        split = _split_ask_run(worktree, sizing_rel)
        if split is not None:
            parent_id, split_id = split
            own = worktree / contract.status_rel(split_id)
            if not own.exists():
                claimed_write.replace_text(
                    own, json.dumps({"status": contract.STATUS_RUNNING, "parent_id": parent_id}, sort_keys=True) + "\n",
                )
            reply = run_close.sibling_release(worktree, split_id, landed_sha=None, closed_by=trail_rel)
    if not reply:
        return None
    fired = set(reply.get("released") or ())
    if not fired:
        return []
    try:
        parent = contract.ParentRecord.from_json(
            json.loads((worktree / contract.parent_record_rel(reply["parent_id"])).read_text(encoding="utf-8"))
        )
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [r for r in parent.runs if fire_command(r.slice_sizing) in fired]


def _released_fires(runs: list) -> list[dict]:
    """``{run_id, sizing, fire}`` per released run: the submit call that starts it."""
    from coordinator_core.warp_fire import fire_command

    return [{"run_id": r.run_id, "sizing": r.slice_sizing, "fire": fire_command(r.slice_sizing)} for r in runs]


def _missing_claims(scratch: Path, require_claims) -> Optional[dict]:
    """A refusal reply when a ``require_claims`` path is not a non-empty JSON array, else None."""
    if require_claims is None:
        return None
    if not isinstance(require_claims, list) or not all(
        isinstance(r, str) and r for r in require_claims
    ):
        return _err("require_claims must be a list of non-empty scratch-relative paths")
    for rel in require_claims:
        p = contained_path(scratch / rel, [scratch])
        if p is None:
            return _err(f"require_claims entry escapes scratch_dir: {rel!r}")
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, list) or not data:
            return _err(f"run is not deliverable: {rel} holds no claims", deliverable=False)
    return None


def _missing_outputs(scratch: Path, require_outputs, name: str = "require_outputs") -> Optional[dict]:
    """A refusal reply when a ``name`` path is not a non-empty regular file, else None."""
    if require_outputs is None:
        return None
    if not isinstance(require_outputs, list) or not all(
        isinstance(r, str) and r for r in require_outputs
    ):
        return _err(f"{name} must be a list of non-empty scratch-relative paths")
    for rel in require_outputs:
        p = contained_path(scratch / rel, [scratch])
        if p is None:
            return _err(f"{name} entry escapes scratch_dir: {rel!r}")
        try:
            landed = p.is_file() and p.stat().st_size > 0
        except OSError:
            landed = False
        if not landed:
            return _err(f"run is not deliverable: {rel} is missing or empty",
                        deliverable=False, evidence_reason="missing_output")
    return None


_SPIKE_TOPIC = "spikes"
_SPIKE_SCHEMA = (
    Path(__file__).resolve().parents[1] / "frontmatter" / "schemas" / "spike-result.schema.json"
)
_SPIKE_NEXT = {"viable": "coordinator:plan", "not-viable": "coordinator:shape"}
INCONCLUSIVE = "inconclusive"


def _inconclusive_problem(scratch: Path, reason: object) -> Optional[str]:
    """Why an explicit inconclusive spike close is refused, else None: it needs a reason, the report it archives,
    and no verdict.md (a verdict closes as viable or not-viable; the schema has no third value)."""
    if not (isinstance(reason, str) and reason.strip()):
        return "inconclusive needs a non-empty reason string"
    if (scratch / "verdict.md").is_file():
        return "inconclusive is refused beside a verdict.md: close with its verdict"
    if not (scratch / "synthesis.md").is_file():
        return "run is not deliverable: inconclusive archives synthesis.md and it is absent from scratch_dir"
    return None


def _spike_verdict(scratch: Path) -> "tuple[Optional[str], Optional[str]]":
    """``(verdict, None)`` for a scratch ``verdict.md`` whose frontmatter validates against spike-result, else ``(None, reason)``."""
    from coordinator_core.frontmatter.primitives import split_frontmatter
    from coordinator_core.frontmatter.schema_validate import validate_frontmatter_obj
    import yaml

    path = scratch / "verdict.md"
    if not path.is_file():
        return None, "run is not deliverable: verdict.md is absent from scratch_dir"
    try:
        split = split_frontmatter(path.read_text(encoding="utf-8"))
        fm = yaml.safe_load(split.fm_text) if split is not None else None
        schema = json.loads(_SPIKE_SCHEMA.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return None, f"run is not deliverable: verdict.md frontmatter unreadable: {exc}"
    if not isinstance(fm, dict):
        return None, "run is not deliverable: verdict.md has no frontmatter mapping"
    result = validate_frontmatter_obj(fm, schema)
    if not result.get("ok"):
        found = "; ".join(f"{e.get('field')}: {e.get('error')}" for e in result.get("errors", ()))
        return None, f"run is not deliverable: verdict.md fails spike-result: {found}"
    return str(fm["verdict"]), None


def _route_sizing_to_shape(worktree: Path, sizing_rel: str) -> Optional[bytes]:
    """Set the sizing's ``route`` to ``shape`` under its lock; the pre-edit bytes when changed, else None."""
    from coordinator_core.frontmatter.primitives import replace_fm_field
    from coordinator_core.locked_write import locked_rmw
    from coordinator_core.ops._research_sizing import _resolve

    target = _resolve(worktree, sizing_rel)
    out: dict[str, bytes] = {}

    def mutate(old: str) -> str:
        new = replace_fm_field(old, "route", "shape")
        if new != old:
            raw = target.read_bytes()
            out["before"] = raw
            return new.replace("\n", "\r\n") if b"\r\n" in raw else new
        return old

    locked_rmw(target, mutate, repo_root=worktree)
    return out.get("before")


def _reclose_without_scratch(worktree: Path, run_id: str, topic_slug: str, params: dict) -> Optional[dict]:
    """The reply for a run whose trail is on disk and whose close commit is at HEAD, else None.

    Writes and commits nothing; only a trail that requested promotion is promoted again.
    """
    if not (run_id and safe_id(run_id) and topic_slug and safe_id(topic_slug)):
        return None
    trail_rel = _research_trail.locate_trail(worktree, run_id)
    if trail_rel is None:
        return None
    sha = _landed_sha(worktree, f"research({topic_slug}): close {run_id}")
    if sha is None:
        return None
    run_dir_rel = posixpath.dirname(trail_rel)
    reply = {
        "ok": True, "exit_code": 0, "committed": True, "deliverable": True, "reclosed": True,
        "sha": sha, "trail": trail_rel, "run_dir": run_dir_rel, "workdir": f"{run_dir_rel}/workdir",
    }
    if params.get("halted_segments") is not None:
        reply["halted_segments"] = params["halted_segments"]
    if _landed_promote_requested(worktree / trail_rel):
        from coordinator_core.ops import research_promote_out

        session_id = str(params.get("session_id") or "") or resolve_current_session_id(worktree) or ""
        promoted = research_promote_out.promote_landed(worktree, run_id, "research.close", session_id)
        if promoted.get("exit_code") != 0:
            reply.update(
                ok=False, exit_code=1, deliverable=False, committed_close=sha,
                error=f"research.close landed the run but promotion failed: {promoted.get('error')}",
                promote_error=promoted.get("error"),
            )
        else:
            reply["promoted"] = {k: promoted.get(k) for k in ("sha", "target", "source_sha")}
    return reply


def _close_sync(worktree: Path, params: dict) -> dict:
    tier = str(params.get("tier") or "")
    tier = rc.LEGACY_TIER_ALIASES.get(tier, tier)
    run_id = str(params.get("run_id") or "")
    topic_slug = str(params.get("topic_slug") or "")
    scratch_raw = str(params.get("scratch_dir") or "")
    outputs = params.get("outputs")
    value_class = str(params.get("value_class") or tier)
    sizing = params.get("sizing")
    topic = params.get("topic")
    met_by = params.get("met_by")
    if met_by is not None and not (
        isinstance(met_by, dict) and met_by and isinstance(sizing, str)
        and all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in met_by.items())
    ):
        return _err("met_by must be a non-empty {row id: landed commit sha} object and needs sizing")

    if topic is not None and not (isinstance(topic, str) and layout.TOPIC_RE.match(topic)):
        return _err(f"topic is not a valid research topic: {topic!r}")
    if tier not in rc.TIERS:
        return _err(f"tier must be one of {list(rc.TIERS)}: {tier!r}")
    if value_class not in rc.VALUE_CLASSES:
        return _err(f"value_class must be one of {list(rc.VALUE_CLASSES)}: {value_class!r}")
    if sizing is not None and not isinstance(sizing, str):
        return _err(f"sizing must be a repo-relative path string: {sizing!r}")
    scratch = Path(scratch_raw)
    if not (scratch_raw and scratch.is_dir()):
        reclosed = _reclose_without_scratch(worktree, run_id, topic_slug, params)
        if reclosed is not None:
            return reclosed
        if not scratch_raw:
            return _err("missing required param: scratch_dir")
        return _err(f"scratch_dir is not a directory: {scratch_raw!r}")
    for name, value in (("run_id", run_id), ("topic_slug", topic_slug)):
        if not value or not safe_id(value):
            return _err(f"{name} is not a safe path segment: {value!r}")
    if outputs is not None and not isinstance(outputs, list):
        return _err("outputs must be a list of scratch-relative paths")
    segment_dirs = params.get("segment_dirs") or []
    if not isinstance(segment_dirs, list) or not all(
        isinstance(d, str) and safe_id(d) for d in segment_dirs
    ):
        return _err(f"segment_dirs must be a list of safe path segments: {segment_dirs!r}")
    halted_segments = params.get("halted_segments")
    if halted_segments is not None and (
        not isinstance(halted_segments, list)
        or not all(isinstance(h, str) and safe_id(h) for h in halted_segments)
    ):
        return _err(f"halted_segments must be a list of safe path segments: {halted_segments!r}")
    gate_segment_dirs = list(segment_dirs)
    require_claims = params.get("require_claims")
    if halted_segments and isinstance(require_claims, list):
        excused = set(halted_segments) & set(segment_dirs)
        require_claims = [
            r for r in require_claims
            if not (isinstance(r, str) and r.replace("\\", "/").split("/", 1)[0] in excused
                    and "/" in r.replace("\\", "/"))
        ]
    require_grounding = params.get("require_grounding", False)
    if not isinstance(require_grounding, bool):
        return _err(f"require_grounding must be a bool: {require_grounding!r}")
    if require_grounding and tier != "scouts":
        return _err(f"require_grounding applies to tier scouts only: {tier!r}")
    require_segment_outputs = params.get("require_segment_outputs")
    if halted_segments and isinstance(require_segment_outputs, list):
        excused_out = set(halted_segments) & set(segment_dirs)
        require_segment_outputs = [
            r for r in require_segment_outputs
            if not (isinstance(r, str) and r.replace("\\", "/").split("/", 1)[0] in excused_out
                    and "/" in r.replace("\\", "/"))
        ]
    problem = (
        _missing_claims(scratch, require_claims)
        or _missing_outputs(scratch, params.get("require_outputs"))
        or _missing_outputs(scratch, require_segment_outputs, "require_segment_outputs")
    )
    if problem:
        if halted_segments is not None:
            problem["halted_segments"] = halted_segments
        return problem
    spike_verdict = None
    if tier == rc.SPIKE_CLASS and params.get("inconclusive") is not None:
        problem = _inconclusive_problem(scratch, params["inconclusive"])
        if problem:
            return _err(problem, deliverable=False)
        spike_verdict = INCONCLUSIVE
        (scratch / INCONCLUSIVE_FILE).write_text(f"# Inconclusive\n\n{params['inconclusive'].strip()}\n", encoding="utf-8")
        if outputs is not None and INCONCLUSIVE_FILE not in outputs:
            outputs = [*outputs, INCONCLUSIVE_FILE]
        if topic is None:
            topic = _SPIKE_TOPIC
    elif tier == rc.SPIKE_CLASS:
        if outputs is not None and "verdict.md" not in outputs:
            return _err("tier spike requires verdict.md among outputs", deliverable=False)
        spike_verdict, problem = _spike_verdict(scratch)
        if problem:
            absent = {} if (scratch / "verdict.md").is_file() else {"evidence_reason": "verdict_absent"}
            return _err(problem, deliverable=False, **absent)
        if topic is None:
            topic = _SPIKE_TOPIC
    open_claims = 0
    fully_grounded = False
    if tier == "scouts":
        report = _research_grounding.GROUNDING_REPORT
        grounding, carry = _grounding_state(scratch)
        problem = None
        if require_grounding and not grounding:
            problem = _err(f"run is not deliverable: {report} is absent or empty", deliverable=False)
        elif grounding:
            found = _research_grounding.grounding_problems(
                grounding, [p.name for p in sorted(scratch.glob("digest-*.md")) if p.is_file()]
            )
            stale_grader = _stale_carried_invented(carry) or (
                any(f.startswith("invented:") for f in found)
                and not _research_grounding.fresh_grader_current(carry)
            )
            fully_grounded = not found and not stale_grader
            if found or stale_grader:
                message = f"run is not deliverable: {report}: " + "; ".join(found)
                extra: dict = {}
                remedies = []
                if stale_grader:
                    remedies.append("invented ruling(s) graded under an older or unrecorded grader prompt")
                if _grounding_predates_a_digest(scratch):
                    remedies.append(f"{report} predates an edited digest")
                if remedies:
                    message += ("; " if found else "") + "; ".join(remedies) + f"; run {_research_grounding.REGROUND_OP}"
                    extra["next_action"] = {
                        "op": _research_grounding.REGROUND_OP,
                        "params": {"run_id": run_id, "scratch_dir": Path(os.path.abspath(scratch)).as_posix()},
                    }
                problem = _err(
                    message,
                    deliverable=False,
                    grounding=_research_grounding.grounding_counts(grounding),
                    **extra,
                )
        if problem:
            if halted_segments is not None:
                problem["halted_segments"] = halted_segments
            return problem
        problem = _build_digest(scratch)
        if problem:
            return _err(problem)
        outputs, segment_dirs = ["digest.md"], []
        if grounding:
            open_claims = _research_grounding.grounding_counts(grounding)[_research_grounding.OPEN]
    group_runs = params.get("group_runs")
    if group_runs is not None:
        if (
            not isinstance(group_runs, list) or not group_runs
            or not all(isinstance(g, str) and g and safe_id(g) for g in group_runs)
        ):
            return _err(f"group_runs must be a non-empty list of safe run ids: {group_runs!r}")
        if run_id not in group_runs:
            return _err(f"group_runs must include this run_id {run_id!r}: {group_runs!r}")
    sizing_rel = None
    audience = None
    permanence = None
    sized = None
    if sizing is not None:
        sized = contained_path(worktree / sizing, [worktree])
        if sized is None:
            return _err(f"trail record refused: sizing escapes the repo: {sizing!r}")
        if not sized.is_file():
            return _err(f"sizing is not on disk: {sizing!r}")
        sizing_rel = os.path.normpath(sizing).replace("\\", "/")
        audience = _sizing_audience(sized)
        permanence = _sizing_permanence(sized)
    meta = {
        "tier": tier, "value_class": value_class, "sizing": sizing, "sizing_rel": sizing_rel,
        "audience": audience, "permanence": permanence, "met_by": met_by,
        "group_runs": group_runs, "topic": topic, "spike_verdict": spike_verdict, "inconclusive_reason": (params["inconclusive"].strip() if spike_verdict == INCONCLUSIVE else None),
        "required_outputs": [*(params.get("require_outputs") or ()), *(require_segment_outputs or ())],
        "session_id": str(params.get("session_id") or "") or resolve_current_session_id(worktree),
    }
    rag_verdict = _rag_gate(
        worktree, run_id, meta["session_id"], halted_segments, gate_segment_dirs, scratch_raw,
        web_only=_web_only_research(scratch, sized), code_lookup=str(params.get("code_lookup") or ""))
    halted_by = rag_verdict.get("halted_by") if rag_verdict else None
    cadence_gap = None
    from coordinator_core.ops.dispatch_emit import rag_use

    if halted_by and fully_grounded and halted_by.get("halted") == rag_use.HALT_PROJECT_RAG_CADENCE:
        cadence_gap, halted_by = halted_by, None
    if halted_by:
        _stamp_rag_use(worktree, run_id, rag_verdict)
        halt = {
            "exit_code": 0, "committed": False, "halted": halted_by.get("halted"),
            "halted_by": halted_by, "rag_use": rag_verdict,
            "next_action": _halt_next_action(
                run_id, halted_by, params.get("rerun_emit"), segment_dirs=gate_segment_dirs
            ),
        }
        if halted_segments is not None:
            halt["halted_segments"] = halted_segments
        return halt
    local_root_raw = params.get("local_root")
    result = _close_committed(
        worktree, scratch, run_id, topic_slug, outputs, segment_dirs, meta,
        str(local_root_raw) if local_root_raw else None, halted_segments,
    )
    if open_claims and result.get("exit_code") == 0:
        result["open"] = open_claims
    if cadence_gap is not None:
        result["cadence_gap"] = cadence_gap
    if result.get("committed") is True and result.get("exit_code") == 0 and not result.get("halted"):
        if rag_verdict:
            result["rag_use"] = rag_verdict
            _stamp_rag_use(worktree, run_id, rag_verdict)
        from coordinator_core.ops.dispatch_emit import ask_contract

        credit = result.get("research_credit")
        if credit:
            ask_contract.stamp_closed_research_asks(worktree, credit["run_id"], None)
        else:
            ask_contract.stamp_closed_research_asks(worktree, run_id, sizing_rel)
    return result


def _halt_next_action(
    run_id: str, halted_by: dict, rerun_emit: object = None, segment_dirs: "Optional[list]" = None
) -> "str | dict":
    """The halt's ``next_action``: a ``dispatch.emit`` call with ``labels`` for a cadence halt carrying ``rerun_emit`` (original pipeline-route params), else prose.

    Only fan-out agent labels (``pipeline_compose.rerun_label_shape_ok``) are named; a cadence halt whose agents are all
    single-call stages gets the close-against-the-existing-synthesis recovery, never a rerun of the research.
    ``segment_dirs=[]`` (a close nesting no segment) makes a research replay's segment-less agents the root segment's, so their labels stay unprefixed.
    """
    from coordinator_core.ops.dispatch_emit.pipeline_compose import rerun_label_shape_ok

    halted = halted_by.get("halted")
    if halted == "project_rag_cadence" and isinstance(rerun_emit, dict) and (
        rerun_emit.get("pipeline") or rerun_emit.get("research") is True or rerun_emit.get("from_sizing")
    ):
        chained = not rerun_emit.get("pipeline")
        labels = []
        single_call = False
        for a in halted_by.get("agents") or ():
            if not (isinstance(a, dict) and a.get("label")):
                continue
            segment = a.get("segment")
            if chained and not isinstance(segment, str) and segment_dirs == []:
                segment = ""  # no nested segment dir: the agent belongs to the root segment
            if chained and not isinstance(segment, str):
                return f"re-run stage {run_id} with example-retrieval-repo ({halted})"
            if rerun_label_shape_ok(a["label"]):
                labels.append(f"{segment}/{a['label']}" if chained and segment else a["label"])
            else:
                single_call = True
        if labels:
            return {"op": "dispatch.emit", "params": {**rerun_emit, "labels": list(dict.fromkeys(labels))}}
        if single_call:
            return (
                f"close run {run_id} against its existing synthesis.md: call research.close again with the same params; "
                f"the single-call stages ({halted}) are not rerun and no research is repeated"
            )
    return f"re-run stage {run_id} with example-retrieval-repo ({halted})"


def _rag_gate(
    worktree: Path, run_id: str, session_id: str,
    halted_segments: Optional[list] = None, segment_dirs: Optional[list] = None, scratch_dir: str = "",
    web_only: bool = False, code_lookup: str = "",
) -> Optional[dict]:
    """The workers' example-retrieval-repo-use verdict, or None when the gate does not apply (tier none, ``web_only``
    research, or an ``engine_corpus_only`` run, whose workers were told not to call example-retrieval-repo).

    An unreadable transcript is ``transcript_unreadable`` without ``halted_by``: unknown never halts.
    """
    from coordinator_core.ops.dispatch_emit import rag_use, stage_rag_gate_op
    from coordinator_core.ops.dispatch_emit.code_lookup import ENGINE_CORPUS_ONLY

    if code_lookup == ENGINE_CORPUS_ONLY:
        return None
    try:
        verdict = stage_rag_gate_op._handler(
            {"repo_root": str(worktree), "run_id": run_id, "session_id": session_id, "stage": "research",
             "halted_segments": list(halted_segments or ()), "segment_dirs": list(segment_dirs or ()),
             "scratch_dir": scratch_dir, "web_only": web_only},
            worktree,
        )
    except Exception as exc:  # noqa: BLE001 -- unknown is never zero and never halts
        verdict = {
            "verdict": rag_use.TRANSCRIPT_UNREADABLE, "rag_calls": 0, "per_worker": [],
            "reason": f"verdict failed: {type(exc).__name__}: {exc}",
        }
    return None if verdict.get("verdict") == "not_applicable" else verdict


def _stamp_rag_use(worktree: Path, run_id: str, verdict: dict) -> None:
    """Write the verdict into the run's existing stage record; a run with no ``run-stage.json`` gets none."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    prior = ask_contract.read_run_stage(worktree, run_id)
    if prior and prior.get("stage") in ask_contract.RUN_STAGES:
        ask_contract.stamp_run_stage(worktree, run_id, prior["stage"], rag_use=verdict)


@register_op("research.close")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "research.close" handler.

    Params: see the module docstring; ``run_id`` and ``topic_slug`` are required for every tier.
    For a reserved split child with committed evidence, pass its ``run_id``, ``sizing`` and
    ``evidence: {sha, trail}`` (full commit SHA and repo-relative trail). Recovery reads Git
    and the named split without re-archiving. Evidence refusals carry ``evidence_reason``.

    Returns (exit_code 0): ``{committed: true, deliverable: true, sha, paths, trail, run_dir, workdir}`` plus
    ``open`` (count of ``## Open questions`` grounding lines, passed not graded) when non-zero;
    local-only adds ``local_only``, ``destination``, ``claims_out``. Returns (exit_code 1):
    ``{committed: false, error}``; a ``require_claims``, ``require_outputs`` or ``require_grounding``
    refusal adds ``deliverable: false``. A success adds ``strays`` (this session's untracked research files
    outside every run dir, not committed) and ``peer_files`` (other untracked ones, another run dir's
    included) when there are any. A ``missing_citation`` error names the question section and quotes the
    offending ``Evidence:`` line; one line may list several archived outputs separated by commas or semicolons. A
    grounding-verdict refusal also adds ``grounding`` (the
    five verdict counts); when a ``digest-*.md`` is newer than ``grounding.md`` that refusal also
    adds ``next_action: {op: "research.reground", params: {run_id, scratch_dir}}`` (absolute
    ``scratch_dir``).
    A fully grounded scouts run whose rag gate halts ``example_retrieval_repo_cadence`` still closes: the reply
    carries ``cadence_gap`` (the halt verdict) beside the committed result; any other halt keeps its return.
    ``halted_segments`` is echoed in every reply when the param was given.
    A reply after a landed commit (a split child's open-rows halt, fresh or replayed, included) says ``committed: true`` and
    carries the commit's ``sha``; an open-rows halt names the rows in ``fact``. An exception after the commit replies
    ``exit_code`` 1, ``committed: true``, ``sha`` and an ``error`` naming the cause; one before it raises.
    A failed close (non-zero ``exit_code``, a ``halted`` value, or a raise, which is re-raised) writes a
    ``research_close_failed`` halt record and adds ``halt_record`` (marker paths, else null with
    ``halt_record_reason``); a committed clean close adds ``halt_record_cleared`` when it ends such a record.
    """
    if repo_root is None:
        return _err("repo_root (engine common_dir) is required for research.close")
    worktree = main_worktree_root(repo_root)
    from coordinator_core.ops.dispatch_emit import research_close_halt as halt

    try:
        # trap: the spawn census follows only a function named directly in to_thread, never a conditional.
        if "evidence" in params:
            reply = await asyncio.to_thread(_recover_research, worktree, params)
        else:
            reply = await asyncio.to_thread(_close_sync, worktree, params)
    except Exception as exc:
        halt.record_raised_close(worktree, params, exc)
        raise
    return halt.settle_close_reply(worktree, params, reply)
