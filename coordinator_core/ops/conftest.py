import pytest

from coordinator_core.testing.fleet_pin import assume_an_author_machine  # noqa: F401


@pytest.fixture(scope="session", autouse=True)
def _drop_cascade_repo_template():
    """Remove the once-built git template ``_init_repo`` leaves in the session Temp."""
    yield
    import shutil
    import sys

    mod = sys.modules.get("coordinator_core.ops.tests.test_deliverable_cascade_kinds")
    for tpl in list(getattr(mod, "_REPO_TEMPLATE", ())):
        shutil.rmtree(tpl.parent, ignore_errors=True)
    if mod is not None:
        mod._REPO_TEMPLATE.clear()
