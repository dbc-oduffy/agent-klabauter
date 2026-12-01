"""baton_page: the four-hour Group EM page, on `tmp_path` fixture repos with the send seam recorded."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core import baton_page
from coordinator_core.ops.dispatch_emit import halt_split_tree

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()
PLAN = "docs/plans/2026-11/p.md"
SIZING = "state/sizings/2026-11/s.yaml"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list:
    baton_page.reset()
    out: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: out.append(text) or True)
    return out


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    for rel, text in (
        (PLAN, "---\ntitle: p\nstatus: reviewed\ndeliverable_id: dlv-1\n---\nbody\n"),
        (SIZING, f'schema: sizing-object\nstatus: routed\nplan: "{PLAN}"\n'),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    return tmp_path


def _baton(root: Path, name: str, created: str, folder: str = "2026-11") -> None:
    path = root / "state" / "handoffs" / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntitle: T {name}\nstatus: open\ndeployment_state: ready_to_fire\ncreated: {created}\n"
        f"deliverable_id: dlv-1\nsizing_object: {SIZING}\n---\nbody\n",
        encoding="utf-8",
    )


def test_an_overdue_month_folder_baton_pages_once_and_a_later_tick_sends_nothing(repo, sent) -> None:
    _baton(repo, "a.md", "2026-11-20")

    acts = baton_page.tick(repo, NOW)

    assert [a["batons"] for a in acts] == [["a.md"]]
    assert len(sent) == 1 and "state/handoffs/2026-11/a.md" in sent[0]
    assert baton_page.tick(repo, NOW + baton_page.INTERVAL_S + 1) == []
    assert len(sent) == 1


def test_a_baton_under_four_hours_old_does_not_page(repo, sent) -> None:
    _baton(repo, "a.md", "2026-11-30")

    assert baton_page.tick(repo, NOW) == []
    assert sent == []


def test_ticks_inside_the_interval_do_nothing(repo, sent) -> None:
    baton_page.tick(repo, NOW)
    _baton(repo, "a.md", "2026-11-20")

    assert baton_page.tick(repo, NOW + baton_page.INTERVAL_S - 1) == []
    assert sent == []
    assert baton_page.tick(repo, NOW + baton_page.INTERVAL_S) != []


def test_twenty_overdue_batons_page_oldest_first_across_messages_none_dropped(repo, sent, monkeypatch) -> None:
    monkeypatch.setattr(baton_page, "MESSAGE_CHARS", 400)
    for n in range(20):
        _baton(repo, f"b{n:02d}.md", f"2026-11-{n + 1:02d}")

    (act,) = baton_page.tick(repo, NOW)

    assert act["batons"] == [f"b{n:02d}.md" for n in range(20)]
    assert len(sent) > 1
    listed = [line.split(" | ")[0].rsplit("/", 1)[-1] for text in sent for line in text.splitlines()[1:]]
    assert listed == [f"b{n:02d}.md" for n in range(20)]


def test_a_failed_send_leaves_the_stamp_unwritten_and_the_next_interval_retries(repo, monkeypatch) -> None:
    baton_page.reset()
    _baton(repo, "a.md", "2026-11-20")
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: False)
    assert baton_page.tick(repo, NOW) == []
    assert not (repo / baton_page.STATE_REL).exists()

    got: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: got.append(text) or True)
    assert baton_page.tick(repo, NOW + baton_page.INTERVAL_S) != []
    assert len(got) == 1


def test_a_newly_overdue_baton_repages_the_whole_list_and_a_relisted_one_pages_again(repo, sent) -> None:
    _baton(repo, "a.md", "2026-11-20")
    baton_page.tick(repo, NOW)
    _baton(repo, "b.md", "2026-11-21")

    (act,) = baton_page.tick(repo, NOW + baton_page.INTERVAL_S)
    assert act["batons"] == ["a.md", "b.md"]

    (repo / "state/handoffs/2026-11/b.md").unlink()
    assert baton_page.tick(repo, NOW + 2 * baton_page.INTERVAL_S) == []
    _baton(repo, "b.md", "2026-11-21")
    assert baton_page.tick(repo, NOW + 3 * baton_page.INTERVAL_S) != []
    assert len(sent) == 3


def _count(texts: list) -> int:
    return sum(1 for t in texts for line in t.splitlines() if line.startswith("- "))


def test_a_first_sweep_backlog_pages_one_message_of_the_oldest_and_a_count(repo, sent) -> None:
    for n in range(40):
        _baton(repo, f"b{n:02d}.md", f"2026-10-{n % 28 + 1:02d}")

    (act,) = baton_page.tick(repo, NOW)

    assert len(sent) == 1
    assert "40 reviewed ready batons" in sent[0] and "session brief" in sent[0]
    assert _count(sent) == baton_page.BACKLOG_MAX == len(act["batons"])
    assert baton_page.tick(repo, NOW + baton_page.INTERVAL_S) == []


def test_after_the_backlog_only_a_newly_overdue_baton_is_listed_with_the_earlier_count(repo, sent) -> None:
    for n in range(40):
        _baton(repo, f"b{n:02d}.md", f"2026-10-{n % 28 + 1:02d}")
    baton_page.tick(repo, NOW)
    sent.clear()
    _baton(repo, "new.md", "2026-11-25")

    (act,) = baton_page.tick(repo, NOW + baton_page.INTERVAL_S)

    assert act["batons"] == ["new.md"]
    assert len(sent) == 1 and _count(sent) == 1
    assert "40 earlier overdue batons already paged" in sent[0]


def test_a_list_within_the_backlog_bound_is_never_condensed_on_a_first_sweep(repo, sent) -> None:
    for n in range(baton_page.BACKLOG_MAX):
        _baton(repo, f"b{n:02d}.md", f"2026-10-{n + 1:02d}")

    (act,) = baton_page.tick(repo, NOW)

    assert len(act["batons"]) == baton_page.BACKLOG_MAX
    assert _count(sent) == baton_page.BACKLOG_MAX
