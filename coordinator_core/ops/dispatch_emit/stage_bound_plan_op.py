"""``dispatch.stage_bound_plan``: stage rows of the plan a run is bound to, with its own receipt. Nothing fires.

Params: ``{run_id, plan_sha256, rows?}``; ``rows`` defaults to every dispatchable row of the bound plan. Refuses a
run with no bound record, another sha, plan bytes that no longer hash to it, and a plan neither approved nor covered
by a recorded ``scope_approval_id``. The stage is ``dispatch.stage_selected_rows``'s, with the bound plan's retired
rows on the manifest and, under a scope approval, plan-stop wording replaced in the staged briefs; then
``bound-stage-receipt.json`` is written inside the same hold. Reply: the selected-rows reply plus ``{bind_id,
plan_sha256, fired: false, receipt_path}``, or ``{ok: False, refusal}``.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_stage, live_run_index, requirements_ledger, stage_ancestry
from coordinator_core.ops.dispatch_emit import plan_bind_contract as pbc
from coordinator_core.ops.dispatch_emit.ask_contract import RELAYED_ASK_HEADING, RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.ask_stage_blocks import REVISIONS_HEADING, SERVED_ROWS_HEADING
from coordinator_core.ops.dispatch_emit.emit import _prompt_head
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY
from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo
from coordinator_core.ops.dispatch_emit.stage_selected_rows_op import (
    APPROVED_STATUSES,
    PLAN_STOP_KEY,
    stage_plan_rows,
)

RETIRED_KEY = "retired_resume_rows"

_DIRECTION_HEADINGS = (
    RELAYED_ASK_HEADING, REVISIONS_HEADING, SERVED_ROWS_HEADING, "## EM diagnosis (not the PM's words)",
)
_NOTES_HEADING = "## Revise notes (binding EM context)"

_PLAN_STOP = re.compile(
    r"""\bstop_after["'`]?\s*[=:]\s*["'`]?plan(?![\w-])"""
    r"|\b(?:stop|park|halt)(?:s|ed|ing|ped|ping)?\s+(?:(?:the|this)\s+run\s+|it\s+)?"
    r"(?:at\s+or\s+after|at|after)\s+(?:the\s+)?plan(?![\w-])"
    r"|\b(?:run|it)\s+(?:is|stays|remains)\s+plan[- ]only\b"
    r"|\bplan[- ]only\s+run\b",
    re.IGNORECASE,
)
_PREFIX = re.compile(r"^(?:[ \t]*>[ \t]?)*[ \t]*")
_ITEM = re.compile(r"(?:[-*][ \t]+(?:(?:\S+[ :])?N\d+(?: at \S+)?:[ \t]*)?|\d+\.[ \t]+)")
_SENTENCE_GAP = re.compile(r"((?<=[.!?])\s+)")


def names_plan_stop(sentence: str) -> bool:
    """True when `sentence` names ``stop_after=plan``, says to stop at or after the plan, or calls the run plan-only."""
    return _PLAN_STOP.search(sentence) is not None


def _blocks(text: str) -> list[tuple[str, str]]:
    """`text` as `(lead, body)` blocks: a lead (quote and list marker) and the lines that continue its prose."""
    out: list[tuple[str, str]] = []
    open_quote: Optional[str] = None
    for line in text.split("\n"):
        quote = _PREFIX.match(line).group(0)
        rest = line[len(quote):]
        item = _ITEM.match(rest)
        if rest and not rest.startswith("#") and not item and quote == open_quote:
            out[-1] = (out[-1][0], f"{out[-1][1]}\n{rest}")
            continue
        marker = item.group(0) if item else ""
        out.append((quote + marker, rest[len(marker):]))
        open_quote = quote if rest and not rest.startswith("#") else None
    return out


def _sentences(text: str) -> list[str]:
    """The distinct plan-stop sentences of `text`, whitespace collapsed."""
    return list(dict.fromkeys(
        " ".join(s.split()) for _, body in _blocks(text) for s in _SENTENCE_GAP.split(body)[::2] if names_plan_stop(s)
    ))


def _replace(text: str, line: str) -> tuple[str, list[str]]:
    """`text` with each plan-stop sentence replaced by `line`, and the distinct sentences replaced."""
    replaced: list[str] = []
    out = []
    for lead, body in _blocks(text):
        parts = _SENTENCE_GAP.split(body)
        hit = False
        for i in range(0, len(parts), 2):
            if names_plan_stop(parts[i]):
                replaced.append(" ".join(parts[i].split()))
                parts[i] = line
                hit = True
        body = "".join(parts) if hit else body
        quote = _PREFIX.match(lead).group(0)
        out.append(lead + body.replace("\n", "\n" + quote))
    return "\n".join(out), list(dict.fromkeys(replaced))


def _under(segment: str, line: str) -> str:
    return f"{segment.rstrip(chr(10))}\n\n{line}\n\n"


def rewrite_brief(text: str, line: str, live_holds: bool) -> tuple[str, list[str], list[str]]:
    """`(brief, replaced, kept)`: plan-stop sentences in the run-direction sections become `line`; the PM block and
    the row's own text keep their bytes, with `line` under either that holds one. `live_holds` appends `line` once
    to a brief that would otherwise carry none."""
    head_line = _prompt_head(None).split("\n", 1)[0]
    found = re.search(r"(?m)^" + re.escape(head_line), text)
    head = found.start() if found else None
    preamble, own = ("", text) if head is None else (text[:head], text[head:])
    starts = [m.start() for h in _DIRECTION_HEADINGS for m in re.finditer(r"(?m)^" + re.escape(h) + "$", preamble)]
    first = min(starts, default=len(preamble))
    kept_head, direction = preamble[:first], preamble[first:]
    at = own.rfind("\n" + _NOTES_HEADING + "\n") if head is not None else -1
    body, notes = (own, "") if at < 0 else (own[:at + 1], own[at + 1:])

    direction, replaced = _replace(direction, line)
    notes, replaced_notes = _replace(notes, line)
    replaced = list(dict.fromkeys([*replaced, *replaced_notes]))
    kept_pm, kept_own = _sentences(kept_head), _sentences(body)
    placed = bool(replaced)
    if kept_pm:
        kept_head, placed = _under(kept_head, line), True
    if kept_own:
        body, placed = _under(body, line), True
    out = kept_head + direction + body + notes
    if not placed and live_holds:
        out = _under(out, line).rstrip("\n") + "\n"
    return out, replaced, list(dict.fromkeys([*kept_pm, *kept_own]))


class _BoundAmend:
    """The bound stage's edits of a fresh stage: retired rows on the manifest and, under a scope approval, the
    staged briefs. `begin` reads the plan and the run's record and scratch dirs; `undo` puts them back whole and
    drops the footprint claim the stage made."""

    def __init__(self, root: Path, record: Path, bound: pbc.BoundPlan, plan_text: str) -> None:
        self.root, self.record, self.bound, self.plan_text = root, record, bound, plan_text
        self.retired: list[str] = []
        self.replaced: list[str] = []
        self.kept: list[str] = []
        self._dirs = (record, root / RUN_DIR_ROOT / record.name)
        self._before: Optional[dict[Path, bytes]] = None

    def _files(self) -> list[Path]:
        # trap: the notes file is append-only and a peer's revise may land during the stage, so it is never put back.
        found = [
            p for d in self._dirs for p in d.rglob("*")
            if p.is_file() and p.name != requirements_ledger.NOTES_FILE and not p.name.endswith(".lock")
        ]
        return [self.root / self.bound.plan_path, *found]

    def begin(self) -> None:
        self._before = {p: p.read_bytes() for p in self._files()}

    def apply(self, snap: stage_ancestry.Snapshot, manifest: dict) -> None:
        self.retired = self._retired(snap, manifest)
        manifest[RETIRED_KEY] = self.retired
        approval = (self.bound.scope_approval_id or "").strip()
        if approval:
            self._rewrite(manifest, approval)

    def undo(self) -> None:
        if self._before is None:
            return
        for path in self._files():
            if path not in self._before:
                path.unlink(missing_ok=True)
        for path, data in self._before.items():
            if not path.is_file() or path.read_bytes() != data:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(path, data, preserve_mode=False)
        live_run_index.remove(self.root, self.record.name)

    def _retired(self, snap: stage_ancestry.Snapshot, manifest: dict) -> list[str]:
        report = pbc.inspect(self.plan_text, self.root / self.bound.plan_path)
        ids = {r["id"] for r in report["retired_rows"] if r["disposition"] != "coded"}
        spine = {r.get("id") for r in load_rows_memo(self.plan_text).rows if isinstance(r, dict)}
        if snap.manifest is not None:
            old = json.loads(snap.manifest.decode("utf-8"))
            was = [r.get("id") for r in old.get("rows") or () if isinstance(r, dict)]
            ids.update(i for i in [*was, *(old.get(RETIRED_KEY) or ())] if i and i not in spine)
        ids.update(manifest.get(RETIRED_KEY) or ())
        return sorted(str(i) for i in ids if i)

    def _live_texts(self) -> list[str]:
        prior = ask_stage._refire_prior(self.record, None)
        texts = [str(n.get("note") or "") for n in ask_stage._refire_notes(self.root, self.record.name, prior)]
        try:
            ledger = requirements_ledger.read_ledger(
                self.root, requirements_ledger.run_dir(self.root, self.record.name)
            )
        except requirements_ledger.LedgerRefused:
            ledger = None
        return texts + [i.text for i in ledger.items] if ledger else texts

    def _put(self, path: Path, data: bytes) -> None:
        if data != path.read_bytes():
            atomic_write_bytes(path, data, preserve_mode=False)

    def _rewrite(self, manifest: dict, approval: str) -> None:
        line = (
            f"Plan stop lifted by scope approval {approval} for plan sha256 {self.bound.plan_sha256}; "
            "only the rows staged here may run."
        )
        live = self._live_texts()
        live_holds = any(_sentences(t) for t in live)
        briefs = {
            row[key] for row in manifest.get("rows") or () for key in ("brief_path", "fallback_brief_path")
            if row.get(key)
        }

        def rewrite(text: str) -> str:
            out, replaced, kept = rewrite_brief(text, line, live_holds)
            self.replaced = list(dict.fromkeys([*self.replaced, *replaced]))
            self.kept = list(dict.fromkeys([*self.kept, *kept]))
            return out

        for rel in sorted(briefs):
            path = self.root / rel
            if path.is_file():
                self._put(path, rewrite(path.read_bytes().decode("utf-8")).encode("utf-8"))
        batch = self.root / RUN_DIR_ROOT / self.record.name / ask_stage.BRIEFS_BATCH_FILE
        if batch.is_file():
            lines = batch.read_bytes().decode("utf-8").split("\n")
            for i, raw in enumerate(lines):
                if raw:
                    entry = json.loads(raw)
                    if entry["path"] in briefs:
                        entry["text"] = rewrite(entry["text"])
                        lines[i] = json.dumps(entry)
            self._put(batch, "\n".join(lines).encode("utf-8"))
        view = self.record / requirements_ledger.LEDGER_VIEW_FILE
        if view.is_file():
            self.kept = list(dict.fromkeys([*self.kept, *_sentences(view.read_text(encoding="utf-8"))]))


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def stage_bound(root: Path, params: dict) -> dict:
    """The ``dispatch.stage_bound_plan`` reply for `params` over the main worktree `root`."""
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    sha = params.get("plan_sha256")
    if not isinstance(sha, str) or not sha.strip():
        return _refuse("plan_sha256 is required", run_id)
    sha = sha.strip().lower()
    raw_rows = params.get("rows")
    if raw_rows is not None and (
        not isinstance(raw_rows, list) or not raw_rows or not all(isinstance(r, str) and r.strip() for r in raw_rows)
    ):
        return _refuse("rows must be a non-empty list of row ids", run_id)
    try:
        bound = pbc.bound_plan(root, run_id, strict=True)
    except pbc.BindRecordMalformed as exc:
        return _refuse(str(exc), run_id)
    if bound is None:
        return _refuse(f"run {run_id} has no bound plan record on this box", run_id)
    if sha != bound.plan_sha256:
        return _refuse(f"plan_sha256 {sha} differs from the bound {bound.plan_sha256}", run_id)
    try:
        data = (root / bound.plan_path).read_bytes()
    except OSError as exc:
        return _refuse(f"bound plan {bound.plan_path} is unreadable: {exc}", run_id)
    if not pbc.holds_pinned(data, bound.plan_sha256):
        got = hashlib.sha256(data).hexdigest()
        return _refuse(f"bound plan {bound.plan_path} hashes to {got}, the bind pins {bound.plan_sha256}", run_id)
    plan_text = data.decode("utf-8").replace("\r\n", "\n")
    if raw_rows is not None:
        rows = list(dict.fromkeys(r.strip() for r in raw_rows))
    else:
        try:
            rows = pbc.inspect(plan_text, root / bound.plan_path)["dispatchable_rows"]
        except pbc.PlanBindRefused as exc:
            return _refuse(str(exc), run_id)
        if not rows:
            return _refuse("the bound plan has no dispatchable row", run_id)
    approval = (bound.scope_approval_id or "").strip()

    def status_refusal(status: Optional[str]) -> Optional[str]:
        if status in APPROVED_STATUSES or approval:
            return None
        return f"plan status {status!r} is not approved and the bind holds no scope_approval_id for it"

    record = record_dir(root, run_id)
    receipt_path = record / pbc.BOUND_RECEIPT_FILE
    amend = _BoundAmend(root, record, bound, plan_text)

    def write_receipt(snap: stage_ancestry.Snapshot, reply: dict) -> None:
        try:
            earlier: Optional[bytes] = receipt_path.read_bytes()
        except FileNotFoundError:
            earlier = None
        receipt = {
            "run_id": run_id,
            "plan_path": bound.plan_path,
            "plan_sha256": bound.plan_sha256,
            "bind_id": bound.bind_id,
            "scope_approval_id": bound.scope_approval_id,
            "scope_approval": {
                "id": approval, "plan_sha256": bound.plan_sha256, "rows": sorted(reply["rows"]),
            } if approval else None,
            "rows": sorted(reply["rows"]),
            "fence": reply[FENCE_KEY],
            "manifest_sha256": hashlib.sha256((record / "manifest.json").read_bytes()).hexdigest(),
            "previous_manifest_sha256": snap.manifest_sha256,
            RETIRED_KEY: amend.retired,
            "plan_stop_replaced": amend.replaced,
            "plan_stop_kept": amend.kept,
            "fired": False,
        }
        if PLAN_STOP_KEY in reply:
            receipt[PLAN_STOP_KEY] = reply[PLAN_STOP_KEY]
        text = json.dumps(receipt, sort_keys=True, ensure_ascii=True) + "\n"
        try:
            atomic_write_bytes(receipt_path, text.encode("ascii"), preserve_mode=False)
        except BaseException:
            if earlier is None:
                receipt_path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(receipt_path, earlier, preserve_mode=False)
            raise

    reply = stage_plan_rows(
        root, {}, run_id, rows, bound.plan_path, status_refusal, on_staged=write_receipt, amend=amend
    )
    if reply.get("ok") is True:
        reply.update(
            bind_id=bound.bind_id, plan_sha256=bound.plan_sha256, fired=False,
            receipt_path=receipt_path.relative_to(root).as_posix(),
        )
    return reply


@register_op(pbc.OP_STAGE_BOUND_PLAN)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.stage_bound_plan": stage the bound plan's rows with their own receipt, firing nothing."""
    if repo_root is None:
        return _refuse(f"{pbc.OP_STAGE_BOUND_PLAN} requires repo_root")
    try:
        return stage_bound(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}")
