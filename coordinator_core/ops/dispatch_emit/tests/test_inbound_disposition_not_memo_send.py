"""A row resolving an inbound memo disposition never projects a cross-repo-memo send; an outbound send still does."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.emit import emit_script
from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row, is_inbound_disposition_row, memo_row_slug
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

from .conftest import REVIEW_KW

_INBOUND_ID = "doe-push-recovery-gem-holder-dirt"
_INBOX = "state/cross-repo/inbox"
_OUTBOX = ".coordinator-local/memo-outbox"

_INBOUND_ROW = (
    "- id: C1\n  title: resolve inbound memo dispositions\n  change_kind: doc-edit\n  performer: em\n"
    f"  surface: {_INBOX}/\n  writes: []\n  receipt: {_INBOUND_ID}\n  disposition: open\n"
    "  body: |\n    Disposition the inbound memo.\n"
)
_OUTBOUND_ROW = (
    "- id: M1\n  title: send the memo\n  change_kind: doc-edit\n  performer: em\n"
    f"  surface: {_OUTBOX}/topic.md\n  writes: []\n  memo_to: example-game-repo-em\n  disposition: open\n"
    "  body: |\n    Send it.\n"
)
_OUTBOUND_RECEIPT_ON_INBOX_ROW = (
    "- id: M2\n  title: reply\n  change_kind: doc-edit\n  performer: em\n"
    f"  surface: {_INBOX}/\n  writes: []\n  memo_to: example-game-repo-em\n  receipt: {_OUTBOX}/sent/reply.md\n"
    "  disposition: open\n  body: |\n    Reply.\n"
)


_CODE_ROW = (
    "- id: K1\n  title: code\n  change_kind: script-edit\n"
    "  surface: pkg/a.py\n  writes:\n    - pkg/a.py\n  disposition: open\n"
    "  body: |\n    Do it.\n"
)


def _plan(tmp_path: Path, *rows: str) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    path = tmp_path / "p.md"
    path.write_text(
        "---\ntitle: p\n---\n\n# p\n\n## Goal\n\ng\n\n## Tasks\n\n```yaml plan-tasks\n" + "".join(rows) + "```\n",
        encoding="utf-8",
    )
    return path


def test_inbound_disposition_row_projects_no_memo_send(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _INBOUND_ROW, _CODE_ROW)
    exclusions: list = []
    read_spine(plan, exclusions=exclusions)
    assert all(e["reason"] != "memo-send" for e in exclusions)
    script = emit_script(plan, repo_root=tmp_path, **REVIEW_KW)
    assert "cross-repo-memo send" not in script
    assert "EM: send" not in script


def test_outbound_memo_send_row_still_projects_send(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _OUTBOUND_ROW, _CODE_ROW)
    exclusions: list = []
    read_spine(plan, exclusions=exclusions)
    assert [(e["id"], e["reason"]) for e in exclusions] == [("M1", "memo-send")]
    script = emit_script(plan, repo_root=tmp_path, **REVIEW_KW)
    assert "EM: send topic" in script
    assert "cross-repo-memo send topic" in script


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_classifier_pins_both_directions(sep: str) -> None:
    inbox = _INBOX.replace("/", sep)
    outbox = _OUTBOX.replace("/", sep)
    inbound = {"surface": inbox + sep, "receipt": _INBOUND_ID}
    assert is_inbound_disposition_row(inbound)
    assert not _is_memo_send_row(inbound)
    assert memo_row_slug(inbound) is None
    many = {"surface": inbox + sep, "writes": [f"{inbox}{sep}a.md", f"{inbox}{sep}b.md"]}
    assert not _is_memo_send_row(many)
    for outbound in (
        {"surface": inbox + sep, "receipt": f"{outbox}{sep}sent{sep}reply.md"},
        {"surface": inbox + sep, "receipt": _INBOUND_ID, "memo_to": "x-em"},
        {"surface": f"{outbox}{sep}topic.md", "receipt": _INBOUND_ID},
        {"kind": "memo-send", "surface": inbox + sep, "receipt": _INBOUND_ID},
        {"surface": inbox + sep},
    ):
        assert not is_inbound_disposition_row(outbound)
        assert _is_memo_send_row(outbound)
    assert memo_row_slug({"surface": inbox + sep, "receipt": f"{outbox}{sep}sent{sep}reply.md"}) == "reply"


def test_outbound_receipt_on_inbox_surface_still_sends(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _OUTBOUND_RECEIPT_ON_INBOX_ROW)
    exclusions: list = []
    read_spine(plan, exclusions=exclusions)
    assert [(e["id"], e["reason"]) for e in exclusions] == [("M2", "memo-send")]
