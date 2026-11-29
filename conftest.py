"""Root test config.

Without pytest-asyncio, pytest skips every async test and still exits 0, so a run on the wrong
interpreter reads green while most driver tests never ran (seen 2026-11-28: 26 passed, 76 skipped,
exit 0). Importing the plugin here makes such a run stop at collection with an error instead.
"""

import pytest_asyncio  # noqa: F401  (the import is the check)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_container_view_left_behind():
    """The container install's mount view is process-wide (`clockbot.readings.mounts`): `launch.build` always sets it
    in a container install, so a test that starts the launcher must not leave it for the next test."""
    from clockbot.readings import mounts
    mounts.activate(None)
    yield
    mounts.activate(None)
