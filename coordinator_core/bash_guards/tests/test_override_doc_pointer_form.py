"""Pins DR-290 form 2 for ``OVERRIDE_KEYS_DOC_DISPLAY``
(``coordinator_core.bash_guards._override_doc``) and its install-time
resolution leg.

DR-290 form 2 is the literal, never-expanded settings-root pointer.
``OVERRIDE_KEYS_DOC_DISPLAY`` is now its canonical carrier (2026-09-03):
this docstring used to cite ``session/guard_unlock_sentinel.py ::
_SETTINGS_ROOT_WIKI_POINTER`` as the shape that "already ships", but that
constant went unread and was removed. This module never runs the DISPLAY
string through
``expanduser``/``Path.home()`` (that would reintroduce the machine-specific
leak DR-290 exists to avoid), and never lets it be reverted to DR-290 form 1
(the repo-qualified relative string) -- that form named this repo
unconditionally, which is exactly the foreign-repo-identity leak
``docs/plans/2026-08-30-the-engine-stops-naming-its-own-repo.md`` closes.

The destination-decision pin (the four criterion markers) mechanically
forbids landing the page under ``<settings-home>/agent-klabauter/`` -- that
destination would make the pointer read
``~/.coordinator-claude-settings/agent-klabauter/docs/reference/
guard-override-keys.md``, which names the repo and self-defeats this
chunk's whole point.
"""

from __future__ import annotations

from unittest import mock

from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME
from coordinator_core.bash_guards._override_doc import (
    OVERRIDE_KEYS_DOC,
    OVERRIDE_KEYS_DOC_DISPLAY,
)
from coordinator_core.install.substrate import _install_agent_klabauter_seed_wiki_page
from pathlib import Path

#: The four foreign-repo-identity markers this plan's exit criterion names.
#: Mirrors the disposition probe's own criterion set — any one of these
#: appearing in a guard MESSAGE a session working in an unrelated repo would
#: see is the exact defect this plan closes.
_CRITERION_MARKERS = ("agent-klabauter", "agent-klabauter", "coordinator-content-repo", "content-engine")


def test_display_form_names_no_repo() -> None:
    for marker in _CRITERION_MARKERS:
        assert marker not in OVERRIDE_KEYS_DOC_DISPLAY, (
            f"OVERRIDE_KEYS_DOC_DISPLAY names {marker!r} — DR-290 form 2 must "
            "name no repo, mechanically forbidding a agent-klabauter/ destination"
        )


def test_display_form_is_settings_root_literal() -> None:
    assert OVERRIDE_KEYS_DOC_DISPLAY.startswith(("~/" + SETTINGS_DIR_NAME + "/", "~/" + LEGACY_SETTINGS_DIR_NAME + "/"))
    assert OVERRIDE_KEYS_DOC_DISPLAY.endswith("guard-override-keys.md")


def test_display_form_is_never_expanded() -> None:
    # A literal `~/...` string is inert until a reader expands it themselves.
    # Simply reading the already-imported constant must never trigger a
    # home-resolution call, on either resolver a wrongly "helpful" future
    # edit might reach for.
    with mock.patch("pathlib.Path.home", side_effect=AssertionError("must not call Path.home()")):
        value = OVERRIDE_KEYS_DOC_DISPLAY
    with mock.patch("os.path.expanduser", side_effect=AssertionError("must not call expanduser")):
        value = OVERRIDE_KEYS_DOC_DISPLAY
    assert value.startswith("~")


def test_resolution_form_stays_split_from_display_form() -> None:
    # NEGATIVE SPEC: the file-resolution form a caller joins to a repo root
    # must stay a bare repo-relative path, never collapsed into the
    # settings-root display string.
    assert OVERRIDE_KEYS_DOC == "docs/reference/guard-override-keys.md"
    assert OVERRIDE_KEYS_DOC != OVERRIDE_KEYS_DOC_DISPLAY


def test_install_leg_lands_at_the_declared_destination(tmp_path: Path) -> None:
    agent_klabauter_root = tmp_path / "agent_klabauter_root"
    settings_home = tmp_path / "settings_home"
    src = agent_klabauter_root / "docs" / "reference" / "guard-override-keys.md"
    src.parent.mkdir(parents=True)
    src.write_text("override keys content\n", encoding="utf-8")

    _install_agent_klabauter_seed_wiki_page(agent_klabauter_root, settings_home, check_only=False)

    dst = settings_home / "coordinator-claude" / "docs" / "wiki" / "guard-override-keys.md"
    assert dst.read_text(encoding="utf-8") == "override keys content\n"
