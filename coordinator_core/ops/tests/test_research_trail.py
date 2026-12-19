"""Pins the research trail record contract (field set, refusals, determinism, deferral flags)."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops import _research_trail as rt
from pathlib import Path


def _repo(**kw):
    base = dict(
        run_id="r-1", sizing="state/sizings/x.yaml", value_class="corpus", tier="corpus",
        destination="repo", paths=["docs/research/2026-10-15-x/a.md", "docs/research/2026-10-15-x/b.md"],
    )
    base.update(kw)
    return rt.record(**base)


def test_trail_rel_is_the_run_dir_trail() -> None:
    assert rt.trail_rel("docs/research/misc/2026-11-03-x") == "docs/research/misc/2026-11-03-x/trail.yaml"


@pytest.mark.parametrize("bad", ["", "/abs/run", "a/../b", "a\\b"])
def test_trail_rel_refuses_an_unsafe_run_dir(bad) -> None:
    with pytest.raises(ValueError):
        rt.trail_rel(bad)


@pytest.mark.parametrize("bad", ["", "a/b", "..", "a b", "a\\b"])
def test_record_refuses_unsafe_run_id(bad) -> None:
    with pytest.raises(ValueError):
        _repo(run_id=bad)


def _write(root, rel, text) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_locate_trail_finds_a_run_dir_trail_by_run_id(tmp_path: Path) -> None:
    _write(tmp_path, "docs/research/misc/2026-11-03-x/trail.yaml", rt.render(_repo(run_id="r-1")))
    _write(tmp_path, "docs/research/misc/2026-11-03-y/trail.yaml", rt.render(_repo(run_id="r-10")))
    assert rt.locate_trail(tmp_path, "r-1") == "docs/research/misc/2026-11-03-x/trail.yaml"
    assert rt.locate_trail(tmp_path, "r-10") == "docs/research/misc/2026-11-03-y/trail.yaml"
    assert rt.locate_trail(tmp_path, "r-2") is None


def test_locate_trail_finds_a_legacy_flat_trail(tmp_path: Path) -> None:
    _write(tmp_path, "docs/research/trail/r-1.yaml", rt.render(_repo()))
    assert rt.locate_trail(tmp_path, "r-1") == "docs/research/trail/r-1.yaml"


def test_locate_trail_is_none_without_a_research_dir_and_refuses_an_unsafe_id(tmp_path: Path) -> None:
    assert rt.locate_trail(tmp_path, "r-1") is None
    with pytest.raises(ValueError):
        rt.locate_trail(tmp_path, "a/b")


def test_repo_record_field_set_and_count() -> None:
    rec = _repo()
    assert list(rec) == [
        "run_id", "sizing", "value_class", "tier", "destination", "permanence", "output_count", "paths",
    ]
    assert rec["output_count"] == 2


def test_permanence_always_renders_working_after_audience():
    lines = rt.render(_repo(audience="client")).splitlines()
    assert lines.index('permanence: "working"') == lines.index('audience: "client"') + 1
    assert not any(line.startswith("promote_requested") for line in lines)
    assert not any(line.startswith("output_class") for line in lines)


def test_a_permanent_request_stamps_working_and_promote_requested():
    rec = _repo(permanence="permanent")
    assert rec["permanence"] == "working" and rec["promote_requested"] is True
    lines = rt.render(rec).splitlines()
    assert lines.index("promote_requested: true") == lines.index('permanence: "working"') + 1


def test_promote_requested_flag_alone_is_kept_for_a_reclose():
    assert _repo(promote_requested=True)["promote_requested"] is True


@pytest.mark.parametrize("bad", ["other", "", "Working", None, 1])
def test_invalid_permanence_is_refused(bad):
    with pytest.raises(ValueError):
        _repo(permanence=bad)


def test_the_old_output_class_keyword_is_gone():
    with pytest.raises(TypeError):
        _repo(output_class="permanent")


def test_non_bool_promote_requested_is_refused():
    with pytest.raises(ValueError):
        _repo(promote_requested="yes")


@pytest.mark.parametrize("value", ["client", "internal"])
def test_audience_is_recorded_and_rendered_after_destination(value):
    text = rt.render(_repo(audience=value))
    lines = text.splitlines()
    assert f'audience: "{value}"' in lines
    assert lines.index(f'audience: "{value}"') == lines.index('destination: "repo"') + 1
    assert lines[0] == 'run_id: "r-1"'


def test_absent_audience_renders_no_line():
    rec = _repo()
    assert "audience" not in rec and "audience" not in rt.render(rec)


@pytest.mark.parametrize("bad", ["other", "", "Client", 1])
def test_invalid_audience_is_refused(bad):
    with pytest.raises(ValueError):
        _repo(audience=bad)


def test_local_only_record_carries_audience():
    rec = rt.record(
        run_id="r-2", sizing=None, value_class="unblock", tier="unblock",
        destination="local-only", paths=None, output_count=3, audience="internal",
    )
    assert rec["audience"] == "internal" and 'audience: "internal"' in rt.render(rec)


def test_repo_ignores_caller_count():
    assert _repo(output_count=99)["output_count"] == 2


def test_bare_ask_sizing_null_and_spike_class_accepted() -> None:
    rec = _repo(sizing=None, value_class="spike", tier="scouts")
    assert rec["sizing"] is None and rec["value_class"] == "spike"
    assert "sizing: null" in rt.render(rec)


@pytest.mark.parametrize("bad", ["/abs/x.md", "Z:" + "/x.md", "a/../b.md", "a\\b.md", ""])
def test_refuses_bad_paths(bad) -> None:
    with pytest.raises(ValueError):
        _repo(paths=[bad])


def test_refuses_bad_sizing() -> None:
    with pytest.raises(ValueError):
        _repo(sizing="/abs/s.yaml")


def test_refuses_bad_destination_and_tier() -> None:
    with pytest.raises(ValueError):
        _repo(destination="elsewhere")
    with pytest.raises(ValueError):
        _repo(tier="nope")


def test_local_only_record_has_no_paths_and_no_absolute() -> None:
    rec = rt.record(
        run_id="r-2", sizing=None, value_class="unblock", tier="unblock",
        destination="local-only", paths=None, output_count=3,
    )
    assert "paths" not in rec and rec["output_count"] == 3
    text = rt.render(rec)
    assert "paths" not in text
    assert "/" not in text.replace("null", "")


def test_legacy_tier_deep_is_recorded_as_unblock() -> None:
    rec = _repo(value_class="unblock", tier="deep")
    assert rec["tier"] == "unblock"
    assert 'tier: "unblock"' in rt.render(rec)


def test_local_only_refuses_paths_and_missing_count() -> None:
    kw = dict(run_id="r-2", sizing=None, value_class="unblock", tier="unblock", destination="local-only")
    with pytest.raises(ValueError):
        rt.record(paths=["docs/x.md"], output_count=1, **kw)
    with pytest.raises(ValueError):
        rt.record(paths=None, **kw)


def test_render_deterministic_lf_and_valid_json_scalars() -> None:
    rec = _repo()
    a = rt.render(rec)
    assert a == rt.render(dict(reversed(list(rec.items()))))
    assert "\r" not in a and a.endswith("\n")
    assert a.splitlines()[0] == 'run_id: "r-1"'
    assert a.splitlines()[-1] == '  - ' + json.dumps(rec["paths"][-1])


_FLAG = {"file": "synthesis.md", "line": 3, "phrase": "PM to confirm", "text": "PM to confirm: drop?"}


def test_deferral_flags_render_as_one_json_line_after_paths_and_parse_as_yaml() -> None:
    import yaml

    text = rt.render(_repo(deferral_flags=[_FLAG]))
    lines = text.splitlines()
    assert lines[-1].startswith("deferral_flags: ")
    assert lines[-1] != "deferral_flags: []"
    assert [ln for ln in lines if ln.startswith("  - ")] == [f"  - {json.dumps(p)}" for p in _repo()["paths"]]
    assert yaml.safe_load(text)["deferral_flags"] == [_FLAG]


def test_no_flags_leaves_the_rendered_trail_byte_identical() -> None:
    assert rt.render(_repo(deferral_flags=[])) == rt.render(_repo()) == rt.render(_repo(deferral_flags=None))
    assert "deferral" not in rt.render(_repo())


def test_a_local_only_record_carries_the_flag_count_and_no_flag_text() -> None:
    rec = rt.record(
        run_id="r-1", sizing=None, value_class="corpus", tier="corpus",
        destination="local-only", paths=None, output_count=1, deferral_flags=[_FLAG, {**_FLAG, "line": 9}],
    )
    text = rt.render(rec)
    assert rec["deferral_flag_count"] == 2 and "deferral_flags" not in rec
    assert "deferral_flag_count: 2" in text and "PM to confirm" not in text


@pytest.mark.parametrize("bad", [{"file": "a"}, {**_FLAG, "line": "3"}, {**_FLAG, "text": None}, "x"])
def test_a_malformed_flag_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        _repo(deferral_flags=[bad])


def test_extends_ignores_the_flag_lines() -> None:
    from coordinator_core.ops import research_close as rc

    first = _repo()["paths"][:1]
    old = rt.render(_repo(paths=first, deferral_flags=[_FLAG]))
    new = rt.render(_repo(deferral_flags=[{**_FLAG, "line": 4}]))
    assert rc._extends(old, new)
