"""research.close refuses a closing markdown output that relaxes or mis-cites a standing PM ruling."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.ops import research_close as rc
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_RULING = Ruling(
    id="private-repo-no-relitigate",
    pm_turn="state/sizings/x.yaml R5",
    scope=("private",),
    text="This is a private repo; do not relitigate it.",
    recorded="2026-11-21",
)


def _scratch(tmp_path: Path, **files: str) -> tuple[Path, list[Path]]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sources = []
    for name, body in files.items():
        path = scratch / name
        path.write_text(body, encoding="utf-8")
        sources.append(path)
    return scratch, sources


def _seeded(tmp_path: Path) -> None:
    assert store.append(tmp_path, _RULING).get("applied") == [_RULING.id]


def test_a_markdown_output_deferring_a_ruling_is_refused_with_its_file(tmp_path):
    _seeded(tmp_path)
    scratch, sources = _scratch(
        tmp_path, **{"synthesis.md": "Whether the private repo needs a licence is pending a PM ruling?\n"}
    )
    (refused,) = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert refused["file"] == "synthesis.md"
    assert refused["message"]


def test_a_nonexistent_lesson_citation_in_an_output_is_refused(tmp_path):
    scratch, sources = _scratch(tmp_path, **{"verdict.md": "See state/lessons/2026-99-99-missing.yaml for why.\n"})
    (refused,) = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert [d["kind"] for d in refused["defects"]] == ["missing_lesson"]


def test_clean_markdown_and_non_markdown_outputs_pass(tmp_path):
    _seeded(tmp_path)
    scratch, sources = _scratch(
        tmp_path,
        **{"synthesis.md": "The probe found three callers.\n", "claims.json": "Whether private is pending a PM ruling?"},
    )
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == []


def test_a_gate_that_raises_refuses_nothing(tmp_path, monkeypatch):
    from coordinator_core.ops.rulings import gate

    def boom(*a, **k):
        raise RuntimeError("register unreadable")

    monkeypatch.setattr(gate, "gate_text", boom)
    scratch, sources = _scratch(tmp_path, **{"out.md": "anything\n"})
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == []
