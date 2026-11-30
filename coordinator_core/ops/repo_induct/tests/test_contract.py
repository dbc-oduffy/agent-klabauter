import jsonschema
import pytest

from coordinator_core.ops.repo_induct._contract import PARAMS_SCHEMA, make_step

GOOD = {"root": "root-fixture", "repo_key": "repos.player_preview", "project_type": "python"}


def test_good_params_validate():
    jsonschema.validate(GOOD, PARAMS_SCHEMA)


@pytest.mark.parametrize("key", ["player_preview", "repos.Player", "repos.", "repos.a-b", "repos.a.b"])
def test_bad_repo_key_refused(key):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**GOOD, "repo_key": key}, PARAMS_SCHEMA)


@pytest.mark.parametrize("missing", ["root", "repo_key", "project_type"])
def test_missing_required_refused(missing):
    params = {k: v for k, v in GOOD.items() if k != missing}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(params, PARAMS_SCHEMA)


def test_extra_property_refused():
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**GOOD, "extra": 1}, PARAMS_SCHEMA)


def test_schema_uses_exported_pattern_and_validator_agrees():
    from coordinator_core.ops.repo_induct._contract import PROJECT_TYPE_PATTERN, is_plain_project_type

    assert PARAMS_SCHEMA["properties"]["project_type"]["pattern"] == PROJECT_TYPE_PATTERN
    assert is_plain_project_type("unreal") and is_plain_project_type("a.b-c_d")
    assert not is_plain_project_type("a..b") and not is_plain_project_type("-x") and not is_plain_project_type("x\n")


def test_canonical_project_types_are_does_set():
    from coordinator_core.ops.repo_induct._contract import is_canonical_project_type

    assert all(is_canonical_project_type(t) for t in ("general", "game-dev", "web-dev", "data-science"))
    assert not any(is_canonical_project_type(t) for t in ("web", "meta", "unreal", "", "General"))


def test_make_step_shape():
    assert make_step("a", "done") == {"step": "a", "status": "done", "detail": "", "changed": []}
    paths = ["p"]
    rec = make_step("b", "failed", "boom", paths)
    paths.append("q")
    assert rec["changed"] == ["p"] and rec["status"] == "failed" and rec["detail"] == "boom"
