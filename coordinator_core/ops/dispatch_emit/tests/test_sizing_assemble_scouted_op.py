"""sizing.assemble_scouted runs sizing-assemble in-process and reports the exit code it observed."""
import pytest
import yaml

from coordinator_core import sizing_assemble
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ops.dispatch_emit import sizing_assemble_scouted_op as op
from coordinator_core.ops.dispatch_emit.ask_contract import OP_SIZING_ASSEMBLE_SCOUTED

_FIELDS = {
    "tshirt": "S",
    "intent": "do x",
    "name": "probe x",
    "premise_provenance": "read",
    "premise_evidence": "read a",
    "exit_criterion": "tests pass",
}
_WRITE = "state/sizings/2026-12/2026-12-01-probe.yaml"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    return tmp_path


def _params(**over):
    return {"fields": dict(_FIELDS), "write": _WRITE, "run_id": "r1", **over}


def test_op_name_is_registered():
    assert OP_SIZING_ASSEMBLE_SCOUTED == "sizing.assemble_scouted"
    assert OP_MODULE_MAP[OP_SIZING_ASSEMBLE_SCOUTED] == op.__name__


def test_valid_fields_write_the_sizing_and_return_the_decision(repo):
    res = op._handler(_params(), repo)
    assert res["exit_code"] == 0
    assert res["sizing_present"] is True
    assert (repo / _WRITE).is_file()
    assert isinstance(res["decision"]["route"], str)
    assert res["decision"]["route"] == "spec-dispatch"


@pytest.mark.parametrize("appetite", ["standard", "small", "medium", "large", None])
def test_scout_appetite_recovery_and_preservation(repo, appetite):
    research = {"class": "scouts"}
    if appetite is not None:
        research["appetite"] = appetite
    res = op._handler(_params(fields={**_FIELDS, "research": research}), repo)

    assert res["exit_code"] == 0 and res["sizing_present"], res["stderr"]
    persisted = yaml.safe_load((repo / _WRITE).read_text(encoding="utf-8"))["research"]
    advisories = [line for line in res["stderr"].splitlines() if "research appetite" in line]
    if appetite == "standard":
        assert persisted["appetite"] == "medium"
        (advisory,) = advisories
        assert all(word in advisory.lower() for word in ("advisory", "standard", "medium"))
    else:
        assert persisted.get("appetite") == appetite
        assert advisories == []


def test_an_invalid_research_appetite_does_not_hide_other_errors(repo):
    fields = {**_FIELDS, "research": {"class": "scouts", "appetite": "standard", "depth": "huge"}}
    res = op._handler(_params(fields=fields), repo)
    assert res["exit_code"] == 2 and not res["sizing_present"]
    assert "--research-depth" in res["stderr"]
    assert "--research-appetite must be" not in res["stderr"]


def test_refused_field_set_returns_the_real_nonzero_exit_and_stderr(repo):
    bad = dict(_FIELDS, tshirt="HUGE")
    res = op._handler(_params(fields=bad), repo)
    assert res["exit_code"] != 0
    assert res["stderr"].strip() != ""
    assert res["sizing_present"] is False
    assert res["decision"] is None


def test_write_flag_is_absolute_under_the_repo_root_not_cwd(repo, monkeypatch):
    seen = {}

    def fake_main(argv):
        seen["argv"] = list(argv)
        return 7

    monkeypatch.setattr(sizing_assemble, "main", fake_main)
    res = op._handler(_params(deliverable_id="dlv-1", relayed_ask_file="state/warp/r/relayed-ask.md"), repo)
    argv = seen["argv"]
    assert argv[argv.index("--write") + 1] == str(repo / _WRITE)
    assert argv[argv.index("--relayed-ask-file") + 1] == str(repo / "state/warp/r/relayed-ask.md")
    assert argv[argv.index("--deliverable-id") + 1] == "dlv-1"
    assert res["exit_code"] == 7
    assert res["sizing_present"] is False


@pytest.mark.parametrize(
    "write",
    [
        "/etc/state/sizings/x.yaml",
        "C:\\state\\sizings\\x.yaml",
        "state/sizings/../../x.yaml",
        "state\\sizings\\..\\x.yaml",
        "state/other/x.yaml",
        "docs/x.yaml",
        "state/sizings",
        "state/sizings/",
    ],
)
def test_write_outside_state_sizings_is_refused_before_main_runs(repo, monkeypatch, write):
    monkeypatch.setattr(sizing_assemble, "main", lambda argv: pytest.fail("main must not run"))
    with pytest.raises(CallerFacingValidationError):
        op._handler(_params(write=write), repo)


@pytest.mark.parametrize(
    "bad",
    [{"fields": "x"}, {"fields": None}, {"write": None}, {"run_id": ""}, {"run_id": 3}],
)
def test_malformed_params_are_refused(repo, bad):
    with pytest.raises(CallerFacingValidationError):
        op._handler(_params(**bad), repo)


def test_no_repository_is_refused():
    with pytest.raises(CallerFacingValidationError):
        op._handler(_params(), None)


def test_backslash_relative_write_under_state_sizings_is_accepted(repo, monkeypatch):
    seen = {}
    monkeypatch.setattr(sizing_assemble, "main", lambda argv: seen.setdefault("argv", list(argv)) and 0)
    op._handler(_params(write="state\\sizings\\2026-12\\x.yaml"), repo)
    argv = seen["argv"]
    assert argv[argv.index("--write") + 1] == str(repo / "state/sizings/2026-12/x.yaml")
