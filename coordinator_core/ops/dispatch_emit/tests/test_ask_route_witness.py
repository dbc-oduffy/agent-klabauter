"""ask_route_witness classifies fixture run dirs and --check refuses a misrouted or sizing-submitted run."""

from __future__ import annotations

import json

import yaml

from coordinator_core.ops.dispatch_emit import ask_route_witness as w

SIZ = "state/sizings/2026-12"


def _run(root, run_id, sizing=None, ask="relayed-ask.md", stem=None):
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    if ask:
        (d / ask).write_text("ask", encoding="utf-8")
    rel = None
    if sizing is not None:
        rel = f"{SIZ}/{stem}.yaml"
        (root / SIZ).mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(yaml.safe_dump(sizing), encoding="utf-8")
    (d / "run.json").write_text(json.dumps({"sizing_rel": rel}), encoding="utf-8")
    return rel


def _sizing(route, tshirt="M", writes=(), research=None):
    doc = {"route": route, "estimate": {"tshirt": tshirt}, "writes": list(writes)}
    if research:
        doc["research"] = research
    return doc


def _fixtures(root):
    _run(root, "ask-20261204T100000-aaaaaa", _sizing("dispatch", writes=["a.py"]), stem="2026-12-04-build-aaaaaa")
    _run(root, "ask-20261204T100001-bbbbbb", _sizing("research", research={"value_class": "corpus"}),
         stem="2026-12-04-research-bbbbbb")
    _run(root, "ask-20261204T100002-cccccc", _sizing("research", writes=["x.py"], research={"value_class": "spike"}),
         stem="2026-12-04-mixed-cccccc")
    (root / SIZ / "2026-12-04-mixed-cccccc-123abc-research.yaml").write_text("{}", encoding="utf-8")
    (root / SIZ / "2026-12-04-mixed-cccccc-123abc-build.yaml").write_text("{}", encoding="utf-8")
    _run(root, "ask-20261204T100003-dddddd")
    _run(root, "ask-20261204T100004-eeeeee", _sizing("research", research={"value_class": "scouts"}),
         stem="2026-12-04-question-eeeeee")
    return [("build", "ask-20261204T100000-aaaaaa"), ("research", "ask-20261204T100001-bbbbbb"),
            ("mixed", "ask-20261204T100002-cccccc"), ("XS", "ask-20261204T100003-dddddd"),
            ("question", "ask-20261204T100004-eeeeee")]


def _args(root, out, pairs):
    argv = ["--repo-root", str(root), "--write", str(out)]
    for c, r in pairs:
        argv += ["--entry", f"{c}={r}"]
    return argv


def test_classify_fields(tmp_path):
    _fixtures(tmp_path)
    got = w.classify(tmp_path, "ask-20261204T100002-cccccc")
    assert got["route"] == "research" and got["research_class"] == "spike"
    assert set(got["split"]) == {"research", "build"}
    assert got["submitted_as"] == "ask"
    express = w.classify(tmp_path, "ask-20261204T100003-dddddd")
    assert express["route"] == "express" and express["sizing_rel"] is None and express["tshirt"] is None


def test_write_then_check_passes_all_five(tmp_path, capsys):
    pairs = _fixtures(tmp_path)
    out = tmp_path / "witness.json"
    assert w.main(_args(tmp_path, out, pairs)) == 0
    assert w.main(["--check", str(out), "--repo-root", str(tmp_path)]) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("ok ")]
    assert len(lines) == 5
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["entries"][0]["source_ask_path"].endswith("relayed-ask.md")


def test_xs_accepts_sized_dispatch_lane(tmp_path):
    _run(tmp_path, "ask-20261204T100010-ffffff", _sizing("dispatch", tshirt="XS"), stem="2026-12-04-xs-ffffff")
    entry = {"class": "XS", **w.classify(tmp_path, "ask-20261204T100010-ffffff")}
    assert w.check_entry(entry) is None
    entry["tshirt"] = "M"
    assert w.check_entry(entry)


def test_check_refuses_sizing_submitted_run(tmp_path, capsys):
    pairs = _fixtures(tmp_path)
    _run(tmp_path, "ask-20261204T100020-999999", _sizing("dispatch", writes=["a.py"]),
         stem="2026-12-04-prior-sizing", ask="relayed-ask.md")
    pairs[0] = ("build", "ask-20261204T100020-999999")
    out = tmp_path / "witness.json"
    assert w.main(_args(tmp_path, out, pairs)) == 0
    assert w.main(["--check", str(out), "--repo-root", str(tmp_path)]) != 0
    assert "build" in capsys.readouterr().err


def test_check_refuses_ask_slug_hash_sizing(tmp_path):
    _run(tmp_path, "ask-0113f8-20261204T100030-abcdef", _sizing("dispatch", writes=["a.py"]),
         stem="2026-12-04-em-0113f8")
    assert w.classify(tmp_path, "ask-0113f8-20261204T100030-abcdef")["submitted_as"] == "sizing"
    _run(tmp_path, "ask-0113f8-20261204T100031-abcdef", _sizing("dispatch", writes=["a.py"]),
         stem="2026-12-04-x-abcdef")
    assert w.classify(tmp_path, "ask-0113f8-20261204T100031-abcdef")["submitted_as"] == "ask"


def test_check_refuses_hand_edited_witness(tmp_path):
    pairs = _fixtures(tmp_path)
    out = tmp_path / "witness.json"
    assert w.main(_args(tmp_path, out, pairs)) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    doc["entries"][0]["route"] = "plan"
    out.write_text(json.dumps(doc), encoding="utf-8")
    assert w.check_witness(out, tmp_path)


def test_check_refuses_misroutes_and_missing_class(tmp_path):
    pairs = _fixtures(tmp_path)
    swapped = [("question", "ask-20261204T100001-bbbbbb") if c == "question" else (c, r) for c, r in pairs]
    out = tmp_path / "w.json"
    w.main(_args(tmp_path, out, swapped))
    assert w.check_witness(out, tmp_path) and "question" in w.check_witness(out, tmp_path)[0]
    w.main(_args(tmp_path, out, pairs[:4]))
    assert any(f.startswith("question: 0 entries") for f in w.check_witness(out, tmp_path))


def test_build_without_writes_refused(tmp_path):
    _run(tmp_path, "ask-20261204T100030-abcabc", _sizing("plan"), stem="2026-12-04-nw-abcabc")
    entry = {"class": "build", **w.classify(tmp_path, "ask-20261204T100030-abcabc")}
    assert "writes" in w.check_entry(entry)


def test_bad_entry_arg_exits_nonzero(tmp_path):
    assert w.main(["--write", str(tmp_path / "o.json"), "--entry", "bogus=x"]) == 2
