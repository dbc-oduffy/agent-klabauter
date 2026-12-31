"""A distilled run's page may live under docs/wiki/ or coordinator/docs/wiki/."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.distill.warp_consumed import check_wiki_pages


def _row(fate: str) -> SimpleNamespace:
    return SimpleNamespace(disposition="DISTILLED", fate=fate)


@pytest.mark.parametrize("home", ["docs/wiki", "coordinator/docs/wiki"])
def test_a_page_in_either_wiki_home_is_found(tmp_path: Path, home: str) -> None:
    page = f"{home}/area/p.md"
    (tmp_path / page).parent.mkdir(parents=True)
    (tmp_path / page).write_text("page\n", encoding="utf-8")
    assert check_wiki_pages(tmp_path, [_row(f"DISTILLED, {page} (run: r1)")]) == ([page], "")


def test_a_page_absent_from_the_home_it_names_is_held(tmp_path: Path) -> None:
    (tmp_path / "docs/wiki").mkdir(parents=True)
    (tmp_path / "docs/wiki/p.md").write_text("page\n", encoding="utf-8")
    pages, reason = check_wiki_pages(tmp_path, [_row("coordinator/docs/wiki/p.md")])
    assert (pages, reason) == (["coordinator/docs/wiki/p.md"], "no-wiki-page")
