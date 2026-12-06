"""The hoist carries one scan through its rewrites; each carried scan equals a fresh scan of the text it describes."""

from __future__ import annotations

import random

import pytest

from coordinator_core.ops.dispatch_emit import prompt_fragments as pf

ANCHOR = "// anchor"
_SENTENCES = [f"Sentence number {k} is long enough to be hoisted on its own merits here. " for k in range(8)]
_SCHEMA = '{"properties": {"alpha": {"type": "string"}, "beta": {"type": "number"}}, "type": "object"}'
_ROW = '[{"name": "alpha", "kind": "string", "doc": "a long enough row to be worth hoisting"}]'


@pytest.fixture(autouse=True)
def _hoisting_on_and_verified(monkeypatch):
    monkeypatch.setattr(pf, "HOIST_ENABLED", True)
    monkeypatch.setattr(pf, "_VERIFY_SCAN", True)


def _script(uses: int = 4) -> str:
    run = " + ".join(f"'{t}'" for t in _SENTENCES)
    lines = []
    for k in range(uses):
        lines.append(f"const s{k} = {_SCHEMA};")
        lines.append(f"const w{k} = {{ schema: {_ROW}, rows: [{_ROW}] }};")
        lines.append(f"const v{k} = {run} + tail{k}; // trailing {k}")
        lines.append(f"const t{k} = `tpl ${{'in'}} {k}` + \"{_SENTENCES[0]}\" + '{_SENTENCES[1]}';")
        lines.append(f"const r{k} = /ab+c/.test(x) ? 1 / {k + 1} : 0;")
    return ANCHOR + "\n" + "\n".join(lines) + "\n"


def test_carried_scans_match_fresh_scans_through_every_stage():
    out = pf.hoist_repeated_fragments(_script(), anchor=ANCHOR)
    assert "_PFC" in out and "const _PF" in out
    assert pf.resolve_fragment_refs(out) == pf.fold_literals(_script())


def test_alias_lines_drop_and_the_carried_scan_follows():
    src = f"{ANCHOR}\nconst _PF1 = 'x';\nconst _PF2 = _PF1;\nconst a = _PF2 + '{_SENTENCES[0]}' + _PF2;\n"
    out, scan = pf._resolve_aliases_scanned(src, pf._scan(src))
    assert out == "".join(("// anchor\n", "const _PF1 = 'x';\n", f"const a = _PF1 + '{_SENTENCES[0]}' + _PF1;\n"))
    fresh = pf._scan(out)
    assert sorted(scan[0]) == sorted(fresh[0]) and sorted(scan[1]) == sorted(fresh[1])


def test_raw_terminators_in_a_literal_are_escaped_and_the_carried_scan_follows():
    src = f"{ANCHOR}\nconst a = 'one\ntwo' + '{_SENTENCES[0]}';\nconst b = '{_SENTENCES[0]}' + 'x\ry';\n"
    out, scan = pf._escape_with_scan(src, pf._scan(src))
    assert "\ntwo" not in out and "\\ntwo" in out
    fresh = pf._scan(out)
    assert sorted(scan[0]) == sorted(fresh[0]) and sorted(scan[1]) == sorted(fresh[1])


def _units_chunks(content: str) -> tuple[str, ...]:
    if not content:
        return ()
    if "\\" not in content and ". " not in content:
        return (content,)
    out: list[str] = []
    cur: list[str] = []
    units = pf._ESC_UNIT.findall(content)
    for k, u in enumerate(units):
        cur.append(u)
        if u == "\\n" or (u == " " and k and units[k - 1] == "."):
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return tuple(out)


def _units_single_quoted(src: str) -> str:
    content = pf._escape_terminators(src[1:-1])
    if src[0] == "'":
        return content
    return "".join('"' if u == '\\"' else "\\'" if u == "'" else u for u in pf._ESC_UNIT.findall(content))


def test_chunk_and_quote_regexes_equal_the_per_unit_walk():
    rng = random.Random(7)
    alphabet = ["a", " ", ".", "\\n", "\\\\", '\\"', "\\.", ". ", "x", "'", '"', "\r", "\\u2028"]
    checked = 0
    for _ in range(20000):
        content = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 14)))
        if "".join(pf._ESC_UNIT.findall(content)) != content:
            continue
        checked += 1
        assert pf._chunks.__wrapped__(content) == _units_chunks(content), repr(content)
        for quote in "'\"":
            src = quote + content + quote
            assert pf._single_quoted_content(src, 0, len(src)) == _units_single_quoted(src), repr(src)
    assert checked > 1000
