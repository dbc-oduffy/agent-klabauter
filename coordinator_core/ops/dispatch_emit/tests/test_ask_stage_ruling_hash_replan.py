"""dispatch.ask_stage records the ruling-gate text hash per row and a replan re-judges the new text."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, ask_stage_receipt
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import build_size_l_plan, isolate_launch_dirs
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_CLEAN = Ruling(
    id="2026-11-25-clean-room",
    pm_turn="state/sizings/s.yaml R1",
    scope=("clean-room", "vendor"),
    text="GoalNet clean-room: never copy vendor code into Main.",
    recorded="2026-11-25",
)
_K1_LINE = "K1 clean-room vendor code copying into Main: confirm the GoalNet clean-room ruling before proceeding?"
_FENCE = "```yaml plan-tasks\n"


class _Literal(str):
    pass


yaml.SafeDumper.add_representer(_Literal, lambda d, v: d.represent_scalar("tag:yaml.org,2002:str", str(v), style="|"))


def _set_row_body(root: Path, plan_rel: str, row_id: str, body: str) -> None:
    path = root / plan_rel
    head, rest = path.read_text(encoding="utf-8").split(_FENCE, 1)
    spine_text, tail = rest.split("```\n", 1)
    spine = yaml.safe_load(spine_text)
    for row in spine:
        if row["id"] == row_id:
            row["body"] = _Literal(body + "\n")
    path.write_text(head + _FENCE + yaml.dump(spine, Dumper=yaml.SafeDumper, sort_keys=False) + "```\n" + tail, encoding="utf-8", newline="\n")


@pytest.fixture
def staged_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str]:
    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    root, plan_rel, run_id = build_size_l_plan(root, rows=2, live_tokens=0)
    assert store.append(root, _CLEAN).get("applied") == [_CLEAN.id]
    return root, plan_rel, run_id


def _receipt(root: Path, run_id: str) -> dict:
    return json.loads((record_dir(root, run_id) / ask_stage_receipt.RECEIPT_NAME).read_text(encoding="ascii"))


def test_a_clean_stage_records_each_judged_row_hash_in_the_receipt(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    reply = ask_stage._handler({"run_id": run_id, "plan_path": plan_rel}, repo_root=root)
    assert "manifest_handle" in reply, reply
    hashes = _receipt(root, run_id)["gate_text_sha256"]
    assert set(hashes) == {"C1", "C2"}
    raw = {r["id"]: r for r in yaml.safe_load((root / plan_rel).read_text(encoding="utf-8").split(_FENCE, 1)[1].split("```\n", 1)[0])}
    joined = "\n\n".join(str(raw["C1"][k]) for k in ("title", "body") if raw["C1"].get(k))
    assert hashes["C1"] == hashlib.sha256(joined.encode("utf-8")).hexdigest()


def test_a_replan_to_a_k1_rewrite_is_rejudged_and_refused_with_the_new_hash(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    first = ask_stage._handler({"run_id": run_id, "plan_path": plan_rel}, repo_root=root)
    assert "manifest_handle" in first, first
    hash_a = _receipt(root, run_id)["gate_text_sha256"]["C1"]

    _set_row_body(root, plan_rel, "C1", _K1_LINE)
    second = ask_stage._handler({"run_id": run_id, "plan_path": plan_rel}, repo_root=root)

    assert ask_stage_receipt.ALREADY_STAGED_KEY not in second
    error = second["error"]
    assert "row C1" in error and "k_decision_rewrite" in error
    k1_line = next(
        n for n, ln in enumerate((root / plan_rel).read_text(encoding="utf-8").splitlines(), 1) if ln.strip().startswith("K1")
    )
    assert f"{plan_rel}:{k1_line} k_decision_rewrite" in error
    assert "judged text_sha256" in error
    hash_b = error.rsplit("judged text_sha256 ", 1)[1].rstrip(") ").strip()
    assert hash_b != hash_a and len(hash_b) == 64


def test_an_unchanged_plan_is_not_rejudged(staged_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, plan_rel, run_id = staged_repo
    params = {"run_id": run_id, "plan_path": plan_rel}
    ask_stage._handler(dict(params), repo_root=root)
    monkeypatch.setattr(ask_stage, "_row_ruling_judgement", lambda *a, **k: pytest.fail("re-judged a landed stage"))
    again = ask_stage._handler(dict(params), repo_root=root)
    assert again.get(ask_stage_receipt.ALREADY_STAGED_KEY) is True
