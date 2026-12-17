from coordinator_core.ops.dispatch_emit.test_red_reask import reask_payload


def _m(failing, detail=(), pre=()):
    return {"failing": list(failing), "failing_detail": list(detail), "pre_existing": list(pre)}


def test_this_run_red_yields_payload_with_message_and_text():
    p = reask_payload(_m(["t.py::a"], [{"node_id": "t.py::a", "message": "AssertionError: x"}]))
    assert p["nodes"] == ["t.py::a"]
    assert p["detail"] == [{"node_id": "t.py::a", "message": "AssertionError: x"}]
    assert p["text"] == "t.py::a: AssertionError: x"


def test_base_only_red_is_none():
    assert reask_payload(_m(["t.py::a"], pre=["t.py::a"])) is None
    assert reask_payload(_m(["t.py::a"]), base_red=["t.py::a"]) is None


def test_mixed_keeps_this_run_ids_in_failing_order():
    p = reask_payload(_m(["t.py::z", "t.py::pre", "t.py::a"], pre=["t.py::pre"]), base_red=["t.py::q"])
    assert p["nodes"] == ["t.py::z", "t.py::a"]


def test_base_red_arg_excludes_ids():
    p = reask_payload(_m(["t.py::a", "t.py::b"]), base_red=iter(["t.py::a"]))
    assert p["nodes"] == ["t.py::b"]


def test_missing_detail_is_empty_message():
    p = reask_payload(_m(["t.py::a"]))
    assert p["detail"] == [{"node_id": "t.py::a", "message": ""}]


def test_message_truncated_to_500():
    p = reask_payload(_m(["t.py::a"], [{"node_id": "t.py::a", "message": "x" * 900}]))
    assert len(p["detail"][0]["message"]) == 500


def test_nothing_failing_is_none():
    assert reask_payload({}) is None
    assert reask_payload(_m([])) is None
