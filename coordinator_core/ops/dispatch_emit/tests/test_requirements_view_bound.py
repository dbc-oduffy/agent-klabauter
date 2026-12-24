"""The requirements view is held to the view limit and the ask-load limit, shortening but never dropping."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_refire, run_notes
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

REL = "state/sizings/2026-10-01-bound.yaml"
RUN = "ask-20261001T000000-aaaaaa"
PREV = "ask-20261001T000000-bbbbbb"


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, str]]) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    doc = {
        "schema": "sizing-object",
        "requirement_register": {"rows": [
            {"id": rid, "source_text": text, "status": "open", "anchor": "revision@2026-10-01T00:00:00Z"}
            for rid, text in rows
        ]},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, width=10**6), encoding="utf-8", newline="\n")
    return tmp_path


def _run_record(root: Path, run_id: str = RUN, **run: object) -> Path:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": REL, **run}), encoding="utf-8")
    return d


def _notes(d: Path, texts: list[str]) -> None:
    lines = [json.dumps({"note": t, "at": f"2026-10-01T10:{i // 60:02d}:{i % 60:02d}Z"}) for i, t in enumerate(texts)]
    (d / rl.NOTES_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _view(d: Path) -> bytes:
    return (d / rl.LEDGER_VIEW_FILE).read_bytes()


def _write(root: Path, d: Path) -> str:
    ledger = rl._write_view(root, d, d.name)
    assert ledger is not None
    return _view(d).decode("utf-8")


def _total(root: Path, d: Path) -> int:
    ledger = rl.read_ledger(root, d)
    loads = rl._whole_loads(root, d, d.name, ledger, rl.carried_notes(root, d.name))
    return len(_view(d)) + sum(size for _, size in loads)


def test_long_notes_and_a_huge_row_fit_the_view_limit_and_keep_every_id(tmp_path, monkeypatch) -> None:
    row = "head of the big row\n" + "x" * 30000
    root = _repo(tmp_path, monkeypatch, [("R1", row)])
    d = _run_record(root)
    _notes(d, [f"note {i} " + "word " * 80 for i in range(60)])
    view = _write(root, d)
    assert len(view.encode("utf-8")) <= rl.LEDGER_VIEW_MAX_BYTES
    assert "## R1 (" in view and "head of the big row" in view
    assert f"Full text: {REL} R1" in view
    held = {i for _, ids in rl_pointers(view) for i in ids}
    assert {f"N{i + 1}" for i in range(60)} <= held
    assert "items are shortened here" in view
    assert rl.read_ledger(root, d).items[0].text == row


def rl_pointers(view: str):
    from coordinator_core.rulings.citations import full_text_pointers

    return full_text_pointers(view)


def test_notes_are_shortened_oldest_first_before_any_row(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "row\n" + "y" * 3000)])
    d = _run_record(root)
    _notes(d, [f"note {i}\n" + "n" * 4000 for i in range(3)])
    view = _write(root, d)
    assert f"Full text: state/warp/{RUN}/notes.jsonl N1" in view
    assert "n" * 4000 in view
    assert "y" * 3000 in view
    assert view.count("n" * 4000) == 1


def test_an_ordinary_view_is_byte_identical(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "z" * 7000)])
    d = _run_record(root)
    view = _write(root, d)
    assert view == rl.render(rl.read_ledger(root, d), RUN)
    assert "Full text:" not in view


@pytest.mark.parametrize("over", [0, 1])
def test_the_view_limit_and_one_byte_over(tmp_path, monkeypatch, over) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "q")])
    d = _run_record(root)
    base = len(_write(root, d).encode("utf-8"))
    text = "q" * (rl.LEDGER_VIEW_MAX_BYTES - base + 1 + over)
    monkeypatch.setattr(rl, "_revision_rows", lambda *a: [])
    _repo_rows(root, [("R1", text)])
    view = _write(root, d)
    assert ("Full text:" in view) is bool(over)
    if not over:
        assert len(view.encode("utf-8")) == rl.LEDGER_VIEW_MAX_BYTES


def _repo_rows(root: Path, rows: list[tuple[str, str]]) -> None:
    doc = yaml.safe_load((root / REL).read_text(encoding="utf-8"))
    doc["requirement_register"]["rows"] = [
        {**doc["requirement_register"]["rows"][0], "id": rid, "source_text": text} for rid, text in rows
    ]
    (root / REL).write_text(yaml.safe_dump(doc, width=10**6), encoding="utf-8", newline="\n")


@pytest.mark.parametrize("over", [0, 1])
def test_the_ask_load_limit_and_one_byte_over(tmp_path, monkeypatch, over) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "row\n" + "r" * 3000)])
    d = _run_record(root)
    base = len(_write(root, d).encode("utf-8"))
    monkeypatch.setattr(rl, "_revision_rows", lambda *a: [])
    (d / "ask.md").write_bytes(b"a" * (rl.ASK_LOAD_MAX_BYTES - base + over))
    view = _write(root, d)
    assert ("Full text:" in view) is bool(over)
    assert _total(root, d) <= rl.ASK_LOAD_MAX_BYTES


def test_all_ask_records_stay_within_the_total_and_ask_files_are_untouched(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [(f"R{i}", f"row {i}\n" + "r" * 2000) for i in range(1, 6)])
    monkeypatch.setattr(rl, "_revision_rows", lambda *a: [])
    d = _run_record(root)
    asks = {"ask.md": b"a" * 7000, "relayed-ask.md": b"b" * 4000, "pm-intent.md": b"c" * 3000}
    for name, data in asks.items():
        (d / name).write_bytes(data)
    _notes(d, ["a short note"])
    _write(root, d)
    assert _total(root, d) <= rl.ASK_LOAD_MAX_BYTES
    assert rl.ask_load_overrun(root, RUN) is None
    assert {n: (d / n).read_bytes() for n in asks} == asks


def test_ask_files_over_the_total_still_write_and_are_named(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [(f"R{i}", f"row {i} first\n" + "r" * 500) for i in range(1, 4)])
    d = _run_record(root)
    (d / "ask.md").write_bytes(b"a" * 20000)
    (d / "pm-intent.md").write_bytes(b"c" * 5000)
    view = _write(root, d)
    report = rl.ask_load_overrun(root, RUN)
    assert report.startswith("ask records load ")
    assert "ask.md 20000" in report and "pm-intent.md 5000" in report
    assert f"requirements.md {len(view.encode('utf-8'))}" in report
    assert report in view
    for i in range(1, 4):
        assert f"## R{i} (" in view and f"> row {i} first\nFull text: {REL} R{i}" in view
    assert (d / "ask.md").read_bytes() == b"a" * 20000


def test_rows_alone_over_the_view_limit_are_all_written_and_reported(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [(f"R{i}", f"{i} " + "w" * 400) for i in range(1, 81)])
    d = _run_record(root)
    view = _write(root, d)
    assert all(f"## R{i} (" in view for i in range(1, 81))
    assert "w" * 81 not in view
    assert "over" in view and rl.ask_load_overrun(root, RUN) is not None


def test_revision_rows_match_the_ones_compose_stages(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "one"), ("R2", "two")])
    d = _run_record(root)
    ledger = rl.read_ledger(root, d)
    assert rl._revision_rows(root, d, RUN, ledger) == ask_compose._revise_register_rows(str(root), RUN)
    assert run_notes.checklist_block([], rl._revision_rows(root, d, RUN, ledger))


def test_rulings_count_line_says_older_verbatims_are_not_counted(tmp_path, monkeypatch) -> None:
    from coordinator_core.rulings import store
    from coordinator_core.rulings.contract import Ruling

    root = _repo(tmp_path, monkeypatch, [("R1", "harden the licensing check")])
    d = _run_record(root)
    store.append(root, Ruling(id="rl-live", pm_turn="s R1", scope=("licensing",), text="x", status="accepted"))
    assert rl.RULINGS_OLDER_NOTE not in _write(root, d)
    for month in ("2026-01", "2026-02", "2026-03"):
        store.upsert_verbatim(root, verbatim_id=f"v{month}", pm_turn="t", text="y", recorded=f"{month}-01")
    assert rl.RULINGS_OLDER_NOTE in _write(root, d)


def _successor(root: Path, monkeypatch) -> tuple[Path, Path]:
    theirs = _run_record(root, PREV)
    mine = root / "state" / "warp" / RUN
    mine.mkdir(parents=True)
    (mine / "run.json").write_text("{}", encoding="utf-8")
    return mine, theirs


def test_inherit_renders_a_bound_successor_within_the_limit(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch, [("R1", "one\n" + "o" * 20000)])
    mine, theirs = _successor(root, monkeypatch)
    (mine / "run.json").write_text(json.dumps({"sizing_rel": REL}), encoding="utf-8")
    (theirs / rl.LEDGER_VIEW_FILE).write_bytes(b"o" * 30000)
    out = halt_refire.inherit_predecessor_state(root, RUN, PREV)
    assert rl.LEDGER_VIEW_FILE in out["inherited"]
    assert len(_view(mine)) <= rl.LEDGER_VIEW_MAX_BYTES and f"Full text: {REL} R1".encode() in _view(mine)


@pytest.mark.parametrize("body,copied", [
    (b"# ledger\nR1\n", True),
    (b"<!-- distilled run shell v1 -->\n", False),
    (b"x" * (rl.LEDGER_VIEW_MAX_BYTES + 1), False),
])
def test_inherit_copies_only_a_bounded_non_shell_when_there_is_nothing_to_render(
    tmp_path, monkeypatch, body, copied,
) -> None:
    root = _repo(tmp_path, monkeypatch, [])
    mine, theirs = _successor(root, monkeypatch)
    (theirs / "run.json").write_text("{}", encoding="utf-8")
    (theirs / rl.LEDGER_VIEW_FILE).write_bytes(body)
    out = halt_refire.inherit_predecessor_state(root, RUN, PREV)
    assert (mine / rl.LEDGER_VIEW_FILE).is_file() is copied
    assert (rl.LEDGER_VIEW_FILE in out["inherited"]) is copied
    assert bool(out.get("skipped")) is (not copied)


def test_notes_that_cannot_fit_are_declared_absent_and_still_binding(tmp_path):
    run = "ask-20261001T000000-bbbbbb"
    dir_ = rl.run_dir(tmp_path, run)
    dir_.mkdir(parents=True)
    (dir_ / "run.json").write_text("{}", encoding="utf-8")
    notes = "".join(
        f'{{"note": "{n} ' + "bind " * 100 + '", "at": "2026-10-01T00:00:00Z"}\n' for n in range(200)
    )
    (dir_ / "notes.jsonl").write_text(notes, encoding="utf-8")
    rl._write_view(tmp_path, dir_, run)
    view = (dir_ / "requirements.md").read_text(encoding="utf-8")
    assert "their words are NOT in this view. Each still binds" in view
