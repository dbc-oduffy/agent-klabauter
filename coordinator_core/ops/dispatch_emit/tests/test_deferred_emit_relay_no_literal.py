from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.tests.test_chain_emit_relay_whole_command import _drive_hop, _relay_params

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

DIGEST = "c2" * 32
BRIEF_FILE = "scratch/warp/brief-spill-aaaaaaaaaaaa.md"


def test_relay_prompt_carries_no_digest_or_brief(tmp_path):
    script = des.write_deferred_script(tmp_path, {
        "ask": "build it", "ask_brief_file": BRIEF_FILE, "em_context_digest": DIGEST,
    })
    text = script.read_text(encoding="utf-8")
    params_path = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", text, re.M)[1]))
    initial_params = json.loads(params_path.read_text(encoding="utf-8"))
    carry_id = initial_params["_bind_chain_carry"]
    assert carry_id == script.name.removesuffix(".workflow.mjs")
    assert initial_params["em_context_digest"] == DIGEST
    assert initial_params["ask_brief_file"] == BRIEF_FILE

    out = _drive_hop({"ask": True, "sizing_path": "stale.yaml"}, carry_id, str(tmp_path))
    (prompt,) = out["prompts"]
    assert all(value not in text and value not in prompt for value in (DIGEST, BRIEF_FILE))
    assert " -c " not in prompt
    reference = _relay_params(out)["_chain_carry"]
    assert reference["id"] == carry_id
    assert reference["owner"] == reference["run_json_parent"]
