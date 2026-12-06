"""registry_get expands a leading ${key}[/tail] reference like the machine-local CLI."""

from __future__ import annotations

import pytest

from coordinator_core.machine_resolver import registry_get


@pytest.fixture
def reg(tmp_path, monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("MACHINE_LOCAL_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    (tmp_path / "registry.toml").write_text('schema = 1\nconcerns = []\n', encoding="utf-8")

    def write(body: str) -> None:
        (tmp_path / "registry.local.toml").write_text(body, encoding="utf-8")

    return write


def test_bare_reference_expands(reg):
    reg('[repos]\nagent_klabauter = "/x/agent-klabauter"\n'
        '[publish.mirrors.agent_klabauter]\npath = "${repos.agent_klabauter}"\n')
    assert registry_get("publish.mirrors.agent_klabauter.path") == "/x/agent-klabauter"


def test_reference_with_tail_joins_single_slash(reg):
    reg('[repos]\nroot = "/x/root/"\n[a]\nb = "${repos.root}//sub/dir"\n')
    assert registry_get("a.b") == "/x/root/sub/dir"


def test_chained_reference(reg):
    reg('[r]\nbase = "/b"\n[m]\nn = "${r.base}"\n[o]\np = "${m.n}/t"\n')
    assert registry_get("o.p") == "/b/t"


def test_cycle_yields_none(reg):
    reg('[a]\nx = "${a.y}"\ny = "${a.x}"\n')
    assert registry_get("a.x") is None


def test_unset_target_yields_none_not_raw_reference(reg):
    reg('[a]\nx = "${a.missing}"\n')
    assert registry_get("a.x") is None


def test_plain_value_and_non_leading_reference_untouched(reg):
    reg('[a]\nplain = "/p"\nmid = "pre-${a.plain}"\n')
    assert registry_get("a.plain") == "/p"
    assert registry_get("a.mid") == "pre-${a.plain}"


def test_depth_limit_yields_none(reg):
    lines = ["[c]"] + [f'k{i} = "${{c.k{i + 1}}}"' for i in range(10)] + ['k10 = "/end"']
    reg("\n".join(lines) + "\n")
    assert registry_get("c.k0") is None
    assert registry_get("c.k5") == "/end"


def test_env_override_target_is_expanded_into(reg, monkeypatch):
    reg('[a]\nx = "${r.base}/t"\n')
    monkeypatch.setenv("MACHINE_LOCAL_R_BASE", "/envbase")
    assert registry_get("a.x") == "/envbase/t"
