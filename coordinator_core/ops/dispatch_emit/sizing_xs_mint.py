"""XS arm of `emit-dispatch-workflow --sizing`: an XS sizing -> one-row plan-tasks spine text.

Pure: returns the spine markdown and the path it belongs at; the caller (`op.py`) writes it. The
frontmatter cites `sizing_object:`, which is what `emit.derive_review_tier` keys the review wave on.
Writes come from the operator because a sizing carries no footprint.
"""

from __future__ import annotations

import functools
import hashlib
import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

import yaml

from coordinator_core.ops.gate_liveness.emit_discharge import CLOSURE_KEY_KINDS
from coordinator_core.ops.dispatch_emit.inventory_mint import (
    _dump_rows,
    _infer_change_kind,
    _refuse_if_directory_shaped,
    _refuse_if_glob,
)
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit.ask_exclusions import drop_excluded, excluded_paths, is_excluded
from coordinator_core.ops.dispatch_emit.ask_named_files import named_test_files
from coordinator_core.git.tracked_case import tracked_spelling
from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import gated_paths, named_paths
from coordinator_core.ops.dispatch_emit.source_memo_ref import sizing_source_memo

XS_ROW_ID = "X1"


def xs_spine_plan_id(stem: str) -> str:
    """`pln-<slug>-<6hex>`, the real-plan form, derived from the sizing stem so a re-mint of the
    same sizing keeps its id."""
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:30].rstrip("-") or "xs"
    return f"pln-{slug}-{hashlib.sha1(stem.encode('utf-8')).hexdigest()[:6]}"


_RUN_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}$")


def recorded_xs_writes(repo_root: Path, sizing_rel: str) -> list[str]:
    """The `X1` writes of the newest earlier run of this sizing whose `manifest.json` recorded
    them, else `[]`. Reads record files only: no tree walk beyond the two run-dir roots, no spawn.

    Runs are `warp-<stem>-<stamp>` dirs and every `ask-<stamp>` record dir that binds the sizing
    (`halted_run.bound_runs`): a halted ask-run's refire reads that run's own manifest."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_run import _run_stamp, bound_runs

    stem = PurePosixPath(str(sizing_rel).replace("\\", "/")).stem
    prefix = f"warp-{stem}-"
    runs: list[Path] = []
    if re.match(r"\d{4}-\d{2}-\d{2}-", stem):
        for name in bound_runs(Path(repo_root), str(sizing_rel)):
            for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
                d = Path(repo_root) / base / name
                if d.is_dir():
                    runs.append(d)
                    break
    else:
        for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
            root = Path(repo_root) / base
            if root.is_dir():
                runs.extend(
                    d for d in root.iterdir()
                    if d.name.startswith(prefix) and _RUN_STAMP.fullmatch(d.name[len(prefix):]) and d.is_dir()
                )
    for run in sorted(runs, key=lambda d: _run_stamp(d.name), reverse=True):
        try:
            rows = json.loads((run / "manifest.json").read_text(encoding="utf-8")).get("rows") or []
        except (OSError, ValueError, AttributeError):
            continue
        for row in rows:
            if isinstance(row, Mapping) and row.get("id") == XS_ROW_ID:
                writes = [w for w in row.get("writes") or () if isinstance(w, str) and w]
                if writes:
                    return _overlap_only(Path(repo_root), writes)
    return []


def _overlap_only(repo_root: Path, writes: list[str]) -> list[str]:
    """Recorded writes narrowed to the live merge's overlap, so a refire never reinherits clean incoming paths;
    `[]` when the merge leaves none or git cannot answer."""
    from coordinator_core.ops.dispatch_emit.merge_ask_scope import MergeOverlapEmpty, merge_overlap_writes

    try:
        return merge_overlap_writes(repo_root, writes)
    except (MergeOverlapEmpty, RuntimeError):
        return []


def _landed_work_closure_key(gate: Mapping, sizing: Mapping, stem: str, gid: str) -> dict:
    """The `closure_key` for a minted `landed-work` gate: the ask's own well-formed key, else a
    deterministic `deliverable` key so the discharging repo has an id to stamp and a re-mint keeps it.

    A gate with no key has no clearance path (`gate_liveness.resolve` -> `no-closure-key`)."""
    given = gate.get("closure_key")
    if isinstance(given, Mapping):
        kind, ident = given.get("kind"), str(given.get("id") or "").strip()
        if kind in CLOSURE_KEY_KINDS and ident:
            return {"kind": kind, "id": ident}
    base = str(sizing.get("deliverable_id") or "").strip() or xs_spine_plan_id(stem)
    return {"kind": "deliverable", "id": f"{base}-{gid.lower()}"}


def _route_plan_bodies(paths: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """`(paths, [(body, sidecar)])` with each `docs/plans/*.md` body replaced by its evidence sidecar
    when the write set also holds a non-body path.

    Trap: an executor never writes a plan body, so on a mixed set the sidecar is the only meaning
    the declaration can have. A plans-only set and any `docs/problems/*.md` body stay as declared."""
    from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
    from coordinator_core.ops.dispatch_emit.spine_read import _PLAN_BODY_RE

    def norm(p: str) -> str:
        return posixpath.normpath(p.replace("\\", "/"))

    def is_body(p: str) -> bool:
        return bool(_PLAN_BODY_RE.search(norm(p).lower()))

    def is_plan_body(p: str) -> bool:
        return is_body(p) and "/plans/" in "/" + norm(p).lower()

    if all(is_body(p) for p in paths) or not any(is_plan_body(p) for p in paths):
        return paths, []
    routed: list[tuple[str, str]] = []
    out: list[str] = []
    for p in paths:
        if is_plan_body(p):
            sidecar = evidence_sidecar_path(Path(norm(p))).as_posix()
            routed.append((p, sidecar))
            out.append(sidecar)
        else:
            out.append(p)
    return list(dict.fromkeys(out)), routed


def _is_plan_or_problem_body(path: str) -> bool:
    from coordinator_core.ops.dispatch_emit.spine_read import _PLAN_BODY_RE

    return bool(_PLAN_BODY_RE.search(posixpath.normpath(path.replace("\\", "/")).lower()))


_EDIT_VERB = re.compile(
    r"\b(?:edit|edits|modify|change|update|add|append|write|strip|remove|delete|rewrite|create|amend|fix|replace|rename)\b",
    re.IGNORECASE,
)


_DETECT_CUE = re.compile(r"\b(?:holds?|contains?|detects?|detected|detection|ancestors?|exists?|present|finds?)\b", re.IGNORECASE)


_CLAUSE_SPLIT = re.compile(r"(?<=[.;!?])\s+|\n")


def _ledger_named_paths(sizing: Mapping, repo_root: Path | None) -> list[str]:
    """Existing repo files the open register rows name literally in a clause an edit verb governs;
    `[]` without a `repo_root`.

    Trap: the verb test is per sentence/clause, never per row: one row can name a path as
    provenance and carry "Fix"/"Add" in another sentence."""
    if repo_root is None:
        return []
    texts = _open_row_texts(sizing)
    governed = [c for t in texts for c in _CLAUSE_SPLIT.split(t) if _EDIT_VERB.search(c)]
    found = named_paths(governed, Path(repo_root), spelling=functools.partial(tracked_spelling, Path(repo_root)))
    # Trap: a CLAUDE.md-class file named only as something to detect is not an edit surface, and it
    # would otherwise mint an EM row nothing performs.
    plain = [p for p in found if not (gated_paths([p]) and _named_only_as_target(p, texts))]
    # A named failing test is an edit surface with no edit verb, so test files skip the verb gate.
    return list(dict.fromkeys([*plain, *named_test_files(texts, Path(repo_root))]))


def _open_row_texts(sizing: Mapping) -> list[str]:
    register = sizing.get("requirement_register")
    rows = register.get("rows") if isinstance(register, Mapping) else None
    return [
        str(r.get(rr.ROW_TEXT) or "")
        for r in rows or ()
        if isinstance(r, Mapping) and r.get(rr.ROW_STATUS) not in (rr.STATUS_DEFERRED, rr.STATUS_WAIVED)
    ]


def ledger_named_test_files(sizing: Mapping, repo_root: Path) -> list[str]:
    """Test files the sizing's open register rows name by node id or bare `test_*` stem, minus the
    ask's exclusions and CLAUDE.md-class paths: the files a run's declared writes must cover."""
    found = named_test_files(_open_row_texts(sizing), Path(repo_root))
    found = drop_excluded(found, excluded_paths(sizing))
    return [p for p in found if not gated_paths([p])]


def _named_only_as_target(path: str, texts: Sequence[str]) -> bool:
    names = {path.lower(), PurePosixPath(path).name.lower()}
    naming = [t for t in texts if any(n in t.lower() for n in names)]
    return bool(naming) and all(_DETECT_CUE.search(t) and not _EDIT_VERB.search(t) for t in naming)


def _is_python_test(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _xs_test_path(paths: Sequence[str], repo_root: Path | None, excluded) -> tuple[str | None, bool]:
    """`(test file, is_new)`: a Python test already in `paths`, else the path beside the first Python
    source there; `(None, False)` when there is no such source. New means absent from the tree, also
    for a listed path: a re-fire lists the test file its first run never created."""

    def absent(rel: str) -> bool:
        return repo_root is not None and not (Path(repo_root) / rel).is_file()

    for path in paths:
        if _is_python_test(path):
            return path, absent(path)
    for path in paths:
        source = PurePosixPath(path)
        if source.suffix != ".py" or source.name == "conftest.py":
            continue
        stem = source.parent.name if source.stem == "__init__" else source.stem
        parent = source.parent
        if repo_root is not None and parent.name != "tests" and (Path(repo_root) / parent / "tests").is_dir():
            parent = parent / "tests"
        candidate = (parent / f"test_{re.sub(r'[^A-Za-z0-9_]', '_', stem)}.py").as_posix()
        if not is_excluded(candidate, excluded) and not gated_paths([candidate]):
            return candidate, repo_root is None or absent(candidate)
    return None, False


def _failing_test_clause(run_id: str, test_path: str | None, is_new: bool) -> str:
    """The X1 body text ordering test, record, fix. `run_id` is the run's record dir name."""
    how = f"`python3 -m pytest {test_path or '<your test file>'}`"
    xs_test = (
        f'{{"run_id":"{run_id}","kind":"xs_test","authored_by":"<your agent name>",'
        f'"how":"{how}","expected_when_true":"<what passes once fixed>"}}'
    )
    xs_none = (
        f'{{"run_id":"{run_id}","kind":"xs_none","authored_by":"<your agent name>",'
        '"reason":"<why no failing test is possible>"}'
    )
    named = f"Test file: {test_path}\n" if test_path else ""
    return (
        "Order: write the failing test, record it while the fix is absent, then make the fix.\n"
        + named
        + f"Record it with: coordinator-invoke dispatch.record_falsifier '{xs_test}'\n"
        "An import the fix adds goes inside the test body, so the test fails instead of failing to collect.\n"
        "When no failing test is possible (such as a text-only edit), record that instead and carry on; "
        f"this does not halt the run: coordinator-invoke dispatch.record_falsifier '{xs_none}'\n"
        "A missing test path is never a reason for xs_none. A refusal because a record already exists "
        "means keep that record and carry on.\n"
        + (
            f"After xs_none, still create {test_path} with a passing test that loads the edited module: "
            "the close test leg selects it and reports a missing file as indeterminate.\n"
            if is_new
            else ""
        )
    )


def _merge_clause(run_id: str) -> str:
    """The X1 body text of a pure merge. invariant: an XS run with no falsifier record closes as
    indeterminate, so the merge records why it has none."""
    xs_none = (
        f'{{"run_id":"{run_id}","kind":"xs_none","authored_by":"<your agent name>",'
        '"reason":"the run only merges existing commits"}'
    )
    return (
        "This run only merges existing commits: a merge without conflicts needs no new test. Record that: "
        f"coordinator-invoke dispatch.record_falsifier '{xs_none}'\n"
        "A conflict resolved by hand changes content. Then, instead of that record and before you resolve it, "
        "record a failing test for the resolved behaviour (kind xs_test, a pytest command in how, "
        "expected_when_true), or give as the xs_none reason why none is possible for that conflict.\n"
    )


class MemoReceiverUnresolvedError(ValueError):
    """An XS write is a memo-outbox draft and no receiver resolves from the sizing, the draft or
    the exit criterion."""


_CRITERION_RECEIVER = re.compile(r"\b(?:(?:sent|send|sends|delivered|addressed)|memo|reply)\s+to\s+`?([A-Za-z0-9][A-Za-z0-9_.-]*)", re.IGNORECASE)
_DRAFT_TO = re.compile(r"^to:[ \t]*(.+?)[ \t]*$", re.MULTILINE)


def _memo_receiver(sizing: Mapping, statement: str, draft: str, repo_root: Path | None) -> str:
    """The receiver of one memo draft: sizing `memo_to`, else the draft's `to:` frontmatter
    (read only when `repo_root` is given and the draft exists), else the role the exit criterion
    says the memo is sent to. Raises `MemoReceiverUnresolvedError` rather than guess."""
    given = sizing.get("memo_to")
    if isinstance(given, str) and given.strip():
        return given.strip()
    if repo_root is not None:
        try:
            head = (Path(repo_root) / draft).read_text(encoding="utf-8")
        except OSError:
            head = ""
        if head.startswith("---"):
            front = head.split("\n---", 1)[0]
            found = _DRAFT_TO.search(front)
            if found and found.group(1).strip("'\" "):
                return found.group(1).strip("'\" ")
    named = _CRITERION_RECEIVER.search(statement)
    if named and named.group(1).rstrip(".-"):
        return named.group(1).rstrip(".-")
    raise MemoReceiverUnresolvedError(
        f"{draft} is a memo-outbox draft but no receiver resolves: add memo_to: to the sizing, "
        "a to: line to the draft, or name the receiver in the exit criterion ('sent to <receiver>')"
    )


def _memo_draft_path(stem: str) -> str:
    """The memo-outbox draft a memo-send-only sizing with no named write sends: `<outbox>/<slug of the sizing stem>.md`."""
    from coordinator_core.session.machinery_paths import MEMO_OUTBOX_RELDIR

    slug = re.sub(r"[^a-z0-9-]+", "-", stem.lower()).strip("-") or "memo"
    return f"{MEMO_OUTBOX_RELDIR}/{slug}.md"


def mint_xs_spine(
    sizing: Mapping,
    *,
    sizing_rel: str,
    writes: Sequence[str],
    out_dir: Path,
    gated: Sequence[Mapping] = (),
    repo_root: Path | None = None,
    conflicts: list[dict[str, str]] | None = None,
    pure_merge: bool = False,
) -> tuple[str, Path]:
    """Return `(spine_text, out_dir / "<sizing-stem>.spine.md")`; raises the inventory_mint
    footprint errors for a glob or directory-shaped `writes` entry, `ValueError` for empty writes.

    A supplied write the ask excludes stays in the footprint and is appended to `conflicts`
    (`{path, sentence, status}`) when the caller passes a list.

    Each `gated` entry (`title`, `owner_repo`, optional `requires`/`id`) is minted as a pathless
    row carrying an uncleared `external_gate`, so a declared external deliverable surfaces as
    withheld instead of vanishing.

    `pure_merge` marks an ask that only merges existing commits: no test path, no test-first order."""
    sizing_rel = str(sizing_rel).replace("\\", "/")
    stem = PurePosixPath(sizing_rel).stem
    paths = [str(w).replace("\\", "/") for w in writes]
    if not paths:
        from coordinator_core.ops.dispatch_emit.ask_footprint import memo_send_only

        if not memo_send_only(sizing, ledger_paths=_ledger_named_paths(sizing, repo_root)):
            raise ValueError("XS arm needs at least one --writes path")
        paths = [_memo_draft_path(stem)]
    excluded = excluded_paths(sizing)
    for path in paths:
        if is_excluded(path, excluded) and conflicts is not None:
            hit = ", ".join(e for e in excluded if is_excluded(path, [e]))
            if all(c.get("path") != path for c in conflicts):
                conflicts.append({"path": path, "sentence": f"ask excludes: {hit}", "status": "conflict"})
    for path in paths:
        _refuse_if_glob(XS_ROW_ID, path, path)
        _refuse_if_directory_shaped(XS_ROW_ID, path, path)

    from coordinator_core.ops.fleet.memo_wire import memo_outbox_topic

    drafts = [p for p in paths if memo_outbox_topic(posixpath.normpath(p))]
    paths = [p for p in paths if p not in drafts]
    ledger = drop_excluded(_ledger_named_paths(sizing, repo_root), excluded)
    ledger = [p for p in ledger if p not in drafts]
    paths = [p for p in paths if p not in ledger]
    em_paths = list(dict.fromkeys(gated_paths([*paths, *ledger])))
    paths = [p for p in paths if p not in em_paths]
    ledger = [p for p in ledger if p not in em_paths]
    paths, routed = _route_plan_bodies(paths) if paths else (paths, [])
    # Trap: the ledger judges an edit to a plan body it names, and the body's sidecar cannot satisfy
    # it, so ledger-named paths join after routing and stay declared as themselves.
    ledger_bodies = [p for p in ledger if _is_plan_or_problem_body(p)]
    if ledger_bodies and any(p not in ledger_bodies for p in [*paths, *ledger]):
        # emit refuses a row mixing an immutable body with ordinary paths, so the bodies get their own row.
        ledger = [p for p in ledger if p not in ledger_bodies]
    else:
        ledger_bodies = []
    paths = list(dict.fromkeys([*paths, *ledger]))

    criterion = sizing.get("exit_criterion")
    statement = str(criterion.get("statement") or "").strip() if isinstance(criterion, Mapping) else ""
    intent = str(sizing.get("intent") or "").strip()
    title = next((ln.strip() for ln in intent.splitlines() if ln.strip()), stem)

    frontmatter: dict = {
        "plan_id": xs_spine_plan_id(stem),
        "run_id": stem,
        "derived_from": "sizing object",
        "sizing_object": sizing_rel,
    }
    source_memo = sizing_source_memo(sizing)
    if source_memo is not None:
        frontmatter["source_memo"] = source_memo
    if sizing.get("deliverable_id"):
        frontmatter["deliverable_id"] = str(sizing["deliverable_id"])
    frontmatter["prime_exit_criterion"] = {"statement": statement}

    post_commit = ""
    if repo_root is not None:
        from coordinator_core.ops.dispatch_emit import bug_close

        bug_ids = bug_close.named_bug_ids(repo_root, statement + "\n" + intent)
        if bug_ids:
            post_commit = bug_close.post_commit_clause(bug_ids) + "\n"

    rows: list[dict] = []
    if paths:
        if pure_merge:
            proof = _merge_clause(Path(out_dir).name)
        else:
            test_path, is_new = _xs_test_path(paths, repo_root, excluded)
            if test_path and test_path not in paths:
                paths = [*paths, test_path]
            proof = _failing_test_clause(Path(out_dir).name, test_path, is_new)
        rows.append(
            {
                "id": XS_ROW_ID,
                "title": title,
                "change_kind": _infer_change_kind(paths),
                "surface": paths[0],
                "body": (
                    f"Spec: {sizing_rel} ({XS_ROW_ID})\n"
                    f"Intent:\n{intent}\n"
                    f"Verification (run acceptance criterion): {statement}\n"
                    + post_commit
                    + proof
                    + "".join(
                        f"{body} is routed to {sidecar}: record plan evidence with coordinator-invoke "
                        "plan.tasks.mutate evidence-append; an executor row never edits a plan body.\n"
                        for body, sidecar in routed
                    )
                ),
                "writes": paths,
            }
        )
    for n, draft in enumerate(drafts, start=1):
        rows.append(
            {
                "id": f"M{n}",
                "title": f"Send memo {PurePosixPath(draft).stem}",
                "change_kind": "doc-edit",
                "surface": draft,
                "kind": "memo-send",
                "memo_to": _memo_receiver(sizing, statement, draft, repo_root),
                "body": (
                    f"Spec: {sizing_rel} (M{n})\n"
                    f"Intent:\n{intent}\n"
                    f"Verification (this row is DONE only when this holds): {statement}\n"
                ),
                "writes": [draft],
            }
        )
    if ledger_bodies:
        rows.append(
            {
                "id": "P1",
                "title": f"Edit {', '.join(ledger_bodies)}",
                "change_kind": "doc-edit",
                "surface": ledger_bodies[0],
                "body": (
                    f"Spec: {sizing_rel} (P1)\n"
                    f"Intent:\n{intent}\n"
                    f"Verification (this row is DONE only when this holds): {statement}\n"
                ),
                "writes": ledger_bodies,
            }
        )
    if em_paths:
        eid = "E1"
        rows.append(
            {
                "id": eid,
                "title": f"EM edits {', '.join(em_paths)} inline",
                "change_kind": "doc-edit",
                "surface": em_paths[0],
                "performer": "em",
                "body": (
                    f"Spec: {sizing_rel} ({eid})\n"
                    f"Intent:\n{intent}\n"
                    f"Verification (this row is DONE only when this holds): {statement}\n"
                    "A dispatched agent cannot write a CLAUDE.md-class surface, so the EM performs this edit "
                    "in its own session and records it with plan.tasks.mutate verb em-discharge.\n"
                ),
                "writes": em_paths,
            }
        )
    for n, g in enumerate(gated, start=2):
        gid = str(g.get("id") or "").strip() or f"X{n}"
        if gid == XS_ROW_ID or any(r["id"] == gid for r in rows):
            gid = f"G{n}"
        gate = {"owner_repo": str(g.get("owner_repo") or "external"), "requires": str(g.get("requires") or "landed-work")}
        if gate["requires"] == "landed-work":
            gate["closure_key"] = _landed_work_closure_key(g, sizing, stem, gid)
        rows.append(
            {
                "id": gid,
                "title": str(g.get("title") or gid),
                "change_kind": "code-edit",
                "surface": sizing_rel,
                "body": f"Spec: {sizing_rel} ({gid})\nDeclared by the ask as owned by {gate['owner_repo']}; withheld.\n",
                "writes": [],
                "external_gate": [gate],
            }
        )

    text = (
        "---\n"
        + yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True, default_flow_style=False)
        + "---\n\n"
        + f"# Minted dispatch spine — {stem}\n\n"
        + f"Derived from `{sizing_rel}` by `dispatch.emit --sizing`.\n"
        + "**Do not hand-edit** — the next mint overwrites this file in place.\n\n"
        + "## Tasks\n\n"
        + "```yaml plan-tasks\n"
        + _dump_rows(rows)
        + "```\n"
    )
    return text, Path(out_dir) / f"{stem}.spine.md"
