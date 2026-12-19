"""gate_text serves its verdict from a cache valid while every file the verdict read is unchanged,
and the uncached detector derives per-ruling and per-sentence data once, not once per pair."""
from __future__ import annotations

import time

import pytest

from coordinator_core.ops.rulings import gate
from coordinator_core.rulings import detect, store
from coordinator_core.rulings.contract import Ruling

PM_TURN_LINE = "pm_turn: docs/notes/turn.md 2026-12-19 cache-ruling"
DEFERRING = "plan.prep_gate scope is pending a PM ruling on thresholds?"
_CALLS: list[int] = []


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    store.append(
        tmp_path,
        Ruling(id="cache-ruling", pm_turn="state/sizings/x.yaml R1", scope=("plan.prep_gate",),
               text="a pending PM ruling is not a state", recorded="2026-11-21"),
    )
    gate._VERDICTS.clear()
    _CALLS.clear()
    real = gate.detect

    def counting(*a, **k):
        _CALLS.append(1)
        return real(*a, **k)

    monkeypatch.setattr(gate, "detect", counting)
    return tmp_path


def _uncached(root, text, **kw):
    rulings = store.load_with_verbatims(root)
    return detect.detect(text, rulings, root, **kw)


def _calls(root) -> int:
    return len(_CALLS)


def test_unchanged_set_and_text_run_the_detector_once(repo):
    first = gate.gate_text(DEFERRING, repo)
    second = gate.gate_text(DEFERRING, repo)
    assert _calls(repo) == 1
    assert first == second == _uncached(repo, DEFERRING)
    second["verdict"] = "mutated"
    assert gate.gate_text(DEFERRING, repo)["verdict"] == first["verdict"]
    assert _calls(repo) == 1


def _add_ruling(root):
    store.append(root, Ruling(id="other", pm_turn="t", scope=("zzz",), text="zzz must hold", recorded="2026-11-22"))


def _edit_ruling(root):
    p = store.register_dir(root) / "cache-ruling.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("is not a state", "is not any state at all"), encoding="utf-8")


def _remove_ruling(root):
    (store.register_dir(root) / "cache-ruling.yaml").unlink()


def _apm_memo(root):
    d = root / store.APM_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "memo.md").write_text("---\nclears: []\n---\nmemo\n", encoding="utf-8")


def _feed(root):
    store.upsert_verbatim(root, verbatim_id="v1", pm_turn="t", text="never skip the gate", recorded="2026-12-01")


@pytest.mark.parametrize("change", [_add_ruling, _edit_ruling, _remove_ruling, _apm_memo, _feed])
def test_a_change_to_the_ruling_set_runs_the_detector_again(repo, change):
    gate.gate_text(DEFERRING, repo)
    change(repo)
    again = gate.gate_text(DEFERRING, repo)
    assert _calls(repo) == 2
    assert again == _uncached(repo, DEFERRING)


def test_a_changed_text_runs_the_detector_again(repo):
    gate.gate_text(DEFERRING, repo)
    gate.gate_text(DEFERRING + " more", repo)
    assert _calls(repo) == 2


def test_an_edited_sizing_runs_the_detector_again(repo):
    sizing = repo / "state/sizings/2026-12/s.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text("pm_verbatims:\n- id: a\n  text: never ship it\n", encoding="utf-8")
    rel = sizing.relative_to(repo).as_posix()
    gate.gate_text("plain text", repo, sizing=rel)
    gate.gate_text("plain text", repo, sizing=rel)
    assert _calls(repo) == 1
    sizing.write_text("pm_verbatims:\n- id: a\n  text: never ship it ever\n", encoding="utf-8")
    gate.gate_text("plain text", repo, sizing=rel)
    assert _calls(repo) == 2


def test_a_run_file_edit_runs_the_detector_again(repo):
    run = repo / "state/warp/run-2026-12-19-a"
    run.mkdir(parents=True)
    gate.gate_text("plain text", repo, run_id=run.name)
    assert _calls(repo) == 1
    (run / "pm-intent.md").write_text("never skip the gate", encoding="utf-8")
    gate.gate_text("plain text", repo, run_id=run.name)
    assert _calls(repo) == 2


def test_a_cited_file_created_runs_the_detector_again(repo):
    text = f"plan text\n{PM_TURN_LINE}\n"
    first = gate.gate_text(text, repo)
    assert any(d["kind"] == "missing_pm_turn" for d in first.get("citation_defects", []))
    gate.gate_text(text, repo)
    assert _calls(repo) == 1
    cited = repo / "docs/notes/turn.md"
    cited.parent.mkdir(parents=True)
    cited.write_text("this overrides the pending PM ruling state", encoding="utf-8")
    again = gate.gate_text(text, repo)
    assert _calls(repo) == 2
    assert again == _uncached(repo, text)
    assert not any(d["kind"] == "missing_pm_turn" for d in again.get("citation_defects", []))


def test_a_raising_detector_is_not_cached(repo, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(gate, "detect", boom)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            gate.gate_text(DEFERRING, repo)
    assert not gate._VERDICTS


def test_a_failed_read_is_not_cached(repo, monkeypatch):
    real = store._register_scan

    def failing(root):
        store.note_failure()
        return real(root)

    monkeypatch.setattr(store, "_register_scan", failing)
    gate.gate_text(DEFERRING, repo)
    gate.gate_text(DEFERRING, repo)
    assert _calls(repo) == 2


def test_a_lesson_citation_is_not_cached(repo):
    text = "see state/lessons/2026-12-01-x.md for why\n"
    gate.gate_text(text, repo)
    gate.gate_text(text, repo)
    assert _calls(repo) == 2


def test_the_cache_is_bounded(repo, monkeypatch):
    monkeypatch.setattr(gate, "_MAX_VERDICTS", 3)
    for i in range(6):
        gate.gate_text(f"text number {i}", repo)
    assert len(gate._VERDICTS) == 3


def _synthesis(lines: int, rulings: list[Ruling]) -> str:
    out = []
    for n in range(lines):
        r = rulings[n % len(rulings)]
        w = r.scope[0]
        k = n % 5
        if k == 0:
            out.append(f"The {w} stage must never skip the {r.scope[1]} check before closing run {n}.")
        elif k == 1:
            out.append(f"The {w} stage will skip the {r.scope[1]} check before closing run {n}, which takes {n % 90 + 1}s.")
        elif k == 2:
            out.append(f"We keep {w} as the standing ruling {r.id} says; nothing here overrides it ({n}).")
        elif k == 3:
            out.append("")
        else:
            out.append(f"Row {n} records the {w} figures and the {r.scope[1]} counts for the closing report.")
        if out[-1]:
            out[-1] += f" Report {n} lists the figures for each stage and the counts for each run, plus the totals."
    return "\n".join(out)


def _rulings(count: int) -> list[Ruling]:
    return [
        Ruling(id=f"ruling-{i}", pm_turn="t", scope=(f"alpha{i}", f"beta{i}", f"gam{i}*"),
               text=f"The alpha{i} stage must never skip the beta{i} check before closing. "
                    f"A closing run takes at most {i + 5}s.",
               recorded="2026-11-01")
        for i in range(count)
    ]


@pytest.mark.parametrize("lines", [359, 1800])
def test_a_first_pass_derives_per_ruling_and_per_sentence_data_once(repo, monkeypatch, lines):
    rulings = _rulings(40)
    for ruling in rulings:
        store.append(repo, ruling)
    text = _synthesis(lines, rulings)
    if lines == 359:
        assert 40_000 < len(text) < 52_000
    else:
        assert len(text) > 200_000
    per_ruling: list[int] = []
    per_sentence: list[str] = []
    real_r, real_s = detect._derive_ruling, detect._derive_sentence
    monkeypatch.setattr(detect, "_derive_ruling", lambda r: (per_ruling.append(1), real_r(r))[1])
    monkeypatch.setattr(detect, "_derive_sentence", lambda s: (per_sentence.append(s), real_s(s))[1])
    detect._RULING_INFOS.clear()
    gate._VERDICTS.clear()
    _CALLS.clear()
    started = time.process_time()
    reply = gate.gate_text(text, repo)
    cpu = time.process_time() - started
    print(f"first-pass gate_text over {len(text)} chars, {len(rulings)} rulings: {cpu * 1000:.0f} ms process CPU")
    assert reply["text_sha256"]
    assert len(_CALLS) == 1
    on_disk = len(store.load_with_verbatims(repo))
    assert len(per_ruling) == on_disk >= len(rulings)
    assert len(per_sentence) == len(set(per_sentence))
    assert len(per_sentence) <= len(detect._sentences(text))
    again = len(per_ruling)
    detect.detect(text, store.load_with_verbatims(repo), repo)
    assert len(per_ruling) == again
